"""全市场「涨停回调 · 强势续攻」扫描引擎。

与标的池盯盘（monitor.py）不同，这里扫描全市场近 N 日涨停过的股票，
用「涨停回调 / 强势续攻」两套战法筛选可能启动主升浪的标的，并补齐量比、
换手率、资金流数据，供 14:00 / 14:40 两个时点推送。两战法分别受配置页
对应开关控制，命中信号合并推送。

数据源全部走 datasource 的缓存与降级链，东财限流时自动切腾讯/同花顺。
"""
from __future__ import annotations

import hashlib
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from . import datasource as ds, mainwave, scanstore, tdxwatch
from .config import AppConfig, effective_config, load_config


def scan_config_key(cfg: AppConfig) -> str:
    fields = {"run_mode", "strategies", "strategy_rules", "market_filter", "market_regime", "fundamental_filter"}
    return hashlib.sha256(cfg.model_dump_json(include=fields).encode()).hexdigest()


class MarketScanState:
    """扫描进度与结果（内存，重启后由 API 主动触发重扫）。"""

    def __init__(self) -> None:
        self.running = False
        self.last_scan: str | None = None
        self.last_duration = 0.0
        self.candidates = 0
        self.scanned = 0
        self.signals: list[dict[str, Any]] = []
        self.last_times: list[str] = []
        self.filtered_out = 0
        self.filter_reasons: dict[str, int] = {}
        self.turnover_filtered = 0   # 换手率上限剔除的候选数（信号质量过滤）
        # 行情实际对应的交易日：交易日=当日，休市/盘前=最近交易日
        self.scan_date: str | None = None
        self.scan_date_label: str | None = None
        self.market_label: str | None = None
        self.is_closed = False
        self.note = ""
        self.outcome = "pending"
        self.warnings: list[str] = []
        self.market_regime: dict[str, Any] = {}
        self.ignition: dict[str, Any] = {}
        self.run_mode: str = "stable"
        self.config_key: str | None = None
        self.last_source: str | None = None   # 上一次扫描来源：手动扫描/手动推送/系统定时
        self.last_saved_at: str | None = None
        self._lock = threading.RLock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "last_scan": self.last_scan,
                "last_duration": round(self.last_duration, 1),
                "candidates": self.candidates,
                "scanned": self.scanned,
                "filtered_out": self.filtered_out,
                "filter_reasons": dict(self.filter_reasons),
                "turnover_filtered": self.turnover_filtered,
                "signal_count": len(self.signals),
                "last_times": list(self.last_times),
                "scan_date": self.scan_date,
                "scan_date_label": self.scan_date_label,
                "market_label": self.market_label,
                "is_closed": self.is_closed,
                "note": self.note,
                "outcome": self.outcome,
                "warnings": list(self.warnings),
                "market_regime": dict(self.market_regime),
                "ignition": dict(self.ignition),
                "run_mode": self.run_mode,
                "config_key": self.config_key,
                "last_source": self.last_source,
                "last_saved_at": self.last_saved_at,
            }


state = MarketScanState()
screen_state = MarketScanState()  # 大屏扫描独立于定时推送，不落盘、不占用推送任务。


def persist_last_scan(result: dict[str, Any], source: str) -> None:
    """成功扫描后保存「上一次全市场机会」快照（含来源标注，重启不丢）。"""
    with state._lock:
        state.last_source = source
        state.last_saved_at = datetime.now().isoformat(timespec="seconds")
    try:
        scanstore.save("scan", {"source": source,
                                "snapshot": state.snapshot(),
                                "signals": result.get("signals", [])})
    except Exception:  # noqa: BLE001
        pass


def last_scan_persisted() -> dict[str, Any] | None:
    """落盘的上一次全市场机会（内存态为空时作回退）。"""
    return scanstore.load("scan")


def current_scan(target: str, cfg: AppConfig, *, screen: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """大屏和尾盘通知共用同一交易日、同一策略配置下的最近扫描。"""
    with state._lock:
        snap = state.snapshot()
        signals = latest_signals()
    if not snap["running"]:
        # 另一进程的定时推送可能更新了落盘记录，不用旧成功记录覆盖新失败。
        saved = last_scan_persisted() or {}
        stored = saved.get("snapshot") or {}
        same_date = str(stored.get("scan_date")).replace("-", "") == target
        if same_date and (not snap["last_scan"] or (stored.get("last_scan") or "") > snap["last_scan"]):
            snap = {**MarketScanState().snapshot(), **stored}
            signals = saved.get("signals") or []
    if screen:
        with screen_state._lock:
            if screen_state.scan_date == target and (screen_state.running or
                    (screen_state.last_scan or "") >= (snap.get("last_scan") or "")):
                snap, signals = screen_state.snapshot(), list(screen_state.signals)
    same_day = str(snap.get("scan_date")).replace("-", "") == target
    changed = same_day and snap["last_scan"] and snap.get("config_key") != scan_config_key(cfg)
    if not same_day or changed:
        note = "请按当前策略配置重新扫描" if changed else "该交易日尚未扫描，点击「立即扫描」获取信号"
        return {**MarketScanState().snapshot(), "running": snap["running"], "note": note}, []
    return snap, [s for s in signals if str(s.get("date")).replace("-", "")[:8] == target]


def _date_fields(state: MarketScanState) -> dict[str, Any]:
    """当前扫描数据对应的交易日标注，供各返回分支复用。"""
    with state._lock:
        return {
            "scan_date": state.scan_date,
            "scan_date_label": state.scan_date_label,
            "market_label": state.market_label,
            "is_closed": state.is_closed,
            "run_mode": state.run_mode,
        }


def _board_of(code: str) -> str:
    """按代码前缀判定板块：main/kcb/cyb/bj/other。"""
    c = str(code).zfill(6)
    if c.startswith(("688", "689")):
        return "kcb"
    if c.startswith(("300", "301")):
        return "cyb"
    if c.startswith(("43", "83", "87", "92", "8")):
        return "bj"
    if c.startswith(("60", "00")):
        return "main"
    return "other"


def _ind_match(a: str, b: str) -> bool:
    """行业名兼容匹配：涨停池所属行业与业绩报表所处行业可能存在截断差异。"""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


CONF_LABEL = {"high": "高置信(建议3x)", "normal": "普通(建议1x)", "probe": "试错(建议0.5x)"}

CONF_ORDER = {"high": 0, "normal": 1, "probe": 2}


def recommend_allocation(signals: list[dict[str, Any]], capital: float,
                         max_count: int = 0, commission_rate: float = 0.00025,
                         commission_min: float = 5.0) -> dict[str, Any]:
    """按可用资金给出具体组合建议（A股100股/手，置信档位+盈利+行业分散优选）。

    资金自管：系统只做"这一笔钱怎么开局"的参考，不预留、不跟踪仓位。
    小资金提示：佣金普遍最低5元/笔，单笔金额过小时成本占比显著上升。
    """
    cands = [s for s in signals if s.get("stage") == "trigger" and s.get("price")]
    cands.sort(key=lambda s: (CONF_ORDER.get(s.get("confidence"), 1),
                              not s.get("profit_pos"),
                              -(s.get("rev_yoy") if s.get("rev_yoy") is not None else -999),
                              -s.get("strength", 0)))
    n_auto = 1 if capital < 3000 else 2 if capital < 6000 else 3 if capital < 10000 else 4
    if max_count and max_count > 0:
        n_target = max(1, min(max_count, max(1, len(cands))))  # 最大只数=目标上限
    else:
        n_target = n_auto
    alloc: list[dict[str, Any]] = []
    used = 0.0
    seen_ind: set[str] = set()
    for s in cands:
        if len(alloc) >= n_target:
            break
        ind = str(s.get("industry") or s["code"])
        if ind in seen_ind:
            continue  # 行业分散
        price = float(s["price"])
        lots = int(capital // max(1, n_target) // (100 * price))
        if lots < 1:
            continue  # 单只手数买不起，换下一候选
        seen_ind.add(ind)
        amt = round(lots * 100 * price, 2)
        used += amt
        alloc.append({"code": s["code"], "name": s.get("name", s["code"]),
                      "price": price, "lots": lots, "shares": lots * 100, "amount": amt,
                      "confidence": s.get("confidence"), "confidence_label": s.get("confidence_label", "")})
    residual = round(capital - used, 2)
    fee_est = 0.0
    for a in alloc:
        fee_est += max(commission_min, a["amount"] * commission_rate) * 2  # 买卖双边
    fee_est = round(fee_est, 2)
    # 成本占比提示：双边佣金/投入 > 0.3% 时提醒（免5低佣一般不会触发）
    fee_pct = (fee_est / used * 100) if used > 0 else 0
    note = ""
    if alloc and fee_pct > 0.3:
        note = (f"双边佣金约 {fee_pct:.2f}%（按佣金率 {commission_rate * 10000:g}‰、"
                f"单笔最低 {commission_min:g} 元估算）：小资金拆分成本偏高，宁少一只也别摊太薄。")
    return {"capital": capital, "n_target": n_target, "alloc": alloc,
            "invested": round(used, 2), "residual": residual, "fee_est": fee_est,
            "fee_pct": round(fee_pct, 2), "note": note}


def attach_confidence(signals: list[dict[str, Any]],
                      pool_ind_cnt: dict[str, int],
                      market_height_prev: int | None,
                      size_tier: str | None) -> None:
    """给信号附加置信档位（回测依据见 config 描述与 2026-11-25 因子研究）。

    - probe（广度不足的试错档点火日）→ 全部试错(0.5x)
    - high（同板块当日涨停≥4 且 昨日市场最高板≥7）→ 高置信(3x)，回测 86.6%/67笔
    - 其余 → 普通(1x)
    """
    for s in signals:
        ind = str(s.get("industry") or "")
        bc = sum(cnt for pind, cnt in pool_ind_cnt.items() if _ind_match(ind, pind))
        s["board_zt_count"] = bc
        s["market_height"] = market_height_prev
        if size_tier == "probe":
            conf = "probe"
        elif bc >= 4 and (market_height_prev or 0) >= 7:
            conf = "high"
        else:
            conf = "normal"
        s["confidence"] = conf
        s["confidence_label"] = CONF_LABEL[conf]


def pass_filter(code: str, name: str, price: float | None,
                f: dict[str, Any]) -> tuple[bool, str]:
    """按市场筛选配置判断候选股是否纳入扫描。返回 (是否通过, 淘汰原因)。"""
    name = str(name or "")
    # ST / *ST / SST / S*ST 一律按 ST 处理
    if "ST" in name.upper():
        if not f.get("include_st", False):
            return False, "ST"
    board = _board_of(code)
    board_keys = {"main": "main_board", "kcb": "kcb", "cyb": "cyb", "bj": "bj"}
    key = board_keys.get(board)
    if key and not f.get(key, True):
        return False, board
    # 其他未识别板块：只要不是 ST 就放行（避免误杀）
    # 价格区间（0 表示不限）
    try:
        lo = float(f.get("min_price", 0) or 0)
        hi = float(f.get("max_price", 0) or 0)
        if price is not None and lo > 0 and hi > 0 and lo <= hi:
            if not (lo <= float(price) <= hi):
                return False, "price"
        elif price is not None and lo > 0 and float(price) < lo:
            return False, "price"
        elif price is not None and hi > 0 and float(price) > hi:
            return False, "price"
    except (TypeError, ValueError):
        pass
    return True, ""


# ----------------------------- 展示排序权重 -----------------------------
# 用 43,305 笔真实信号（含卖出规则的实际成交收益）回查日线做的体检，
# 见 backtests/bt5y_rankweight.py / bt5y/rankweight_bins.csv：
#   1) 量能（当日量/昨日量）严格单调，越缩越好：<0.5 +4.37% / 0.5~0.7 +1.28% /
#      0.7~0.85 +0.86% / 0.85~1.0 -0.40% / 1.3~1.6 -0.98% / >3.0 -2.63%。
#      故温和区间取配置（默认 0.7~1.0，用户口径），两侧线性衰减。
#   2) 位置（距前 60 日最高）在 -30% 处断层：≤-30% +2.53%/胜率 54.5%，
#      -30~-20 -0.34%，创新高（>0）-2.69%。分档据此细化。
#   3) 强势续攻同样适用低位优先（≤-30% +1.57% vs 创新高 -2.98%），
#      不做中性化——之前"天生高位"的假设被数据推翻。
# 全部**只做同批信号内部排序，不做过滤**：逐年不稳，硬过滤会连妖股一起砍。
POS_BANDS = ((-30.0, 1.0), (-20.0, 0.82), (-10.0, 0.66),
             (-5.0, 0.56), (0.0, 0.30), (999.0, 0.05))


def _rank_profile(d: pd.DataFrame, strategy: str = "",
                  vol_lo: float = 0.7, vol_hi: float = 1.0) -> dict[str, Any]:
    """计算排序权重特征。口径与 backtests/bt5y_relay.py 完全一致：

    vprev  = 当日量 / 昨日量
    vr5    = 当日量 / 前 5 日均量（不含当日）
    dist60h= 收盘 / 前 60 日最高（不含当日） - 1，单位 %
    """
    out: dict[str, Any] = {"vprev": None, "vr5": None, "dist20h": None,
                           "dist60h": None, "vol_pt": 0.0, "pos_pt": 0.5,
                           "rank_score": 0, "rank_tag": "—", "rank_note": ""}
    if d is None or len(d) < 6:
        return out
    try:
        vol = d["volume"].astype(float)
        close = d["close"].astype(float)
        high = d["high"].astype(float)
        cur_v, prev_v = float(vol.iloc[-1]), float(vol.iloc[-2])
        base5 = float(vol.iloc[-6:-1].mean())
        vprev = cur_v / prev_v if prev_v > 0 else None
        vr5 = cur_v / base5 if base5 > 0 else None
        c = float(close.iloc[-1])
        hh20 = float(high.iloc[-21:-1].max()) if len(d) >= 21 else None
        hh60 = float(high.iloc[-61:-1].max()) if len(d) >= 61 else None
        dist20h = (c / hh20 - 1.0) * 100 if hh20 and hh20 > 0 else None
        dist60h = (c / hh60 - 1.0) * 100 if hh60 and hh60 > 0 else None
    except (KeyError, IndexError, TypeError, ValueError):
        return out
    out.update({"vprev": round(vprev, 2) if vprev is not None else None,
                "vr5": round(vr5, 2) if vr5 is not None else None,
                "dist20h": round(dist20h, 1) if dist20h is not None else None,
                "dist60h": round(dist60h, 1) if dist60h is not None else None})

    # ① 温和量项：区间内满分，两侧线性衰减（左 0.5 跨到 0、右 1.7 跨到 0）
    lo = max(0.0, float(vol_lo))
    hi = max(lo + 1e-6, float(vol_hi))
    vol_pt = 0.0
    if vprev is not None:
        if lo <= vprev <= hi:
            vol_pt = 1.0
        elif vprev < lo:
            vol_pt = max(0.0, 1.0 - (lo - vprev) / 0.5)
        else:
            vol_pt = max(0.0, 1.0 - (vprev - hi) / 1.7)
    out["vol_pt"] = round(vol_pt, 3)

    # ② 位置项：距 60 日高越远越高分（-30% 断层，创新高垫底），全战法一致
    pos_pt = 0.5
    if dist60h is not None:
        pos_pt = POS_BANDS[-1][1]
        for hi_pct, sc in POS_BANDS:
            if dist60h <= hi_pct:
                pos_pt = sc
                break
    out["pos_pt"] = round(pos_pt, 3)
    out["rank_score"] = int(round((vol_pt * 0.5 + pos_pt * 0.5) * 100))

    tags: list[str] = []
    if vprev is not None:
        if vol_pt >= 0.999:
            tags.append("温和量")
        elif vprev > 1.6:
            tags.append("巨量")
        elif vprev < 0.5:
            tags.append("极缩")
    if dist60h is not None:
        if pos_pt >= 0.99:
            tags.append("深低位")
        elif pos_pt >= 0.8:
            tags.append("低位")
        elif pos_pt <= 0.1:
            tags.append("创新高")
    out["rank_tag"] = "·".join(tags) or "中性"
    bits = []
    if vprev is not None:
        bits.append(f"量能{vprev:.2f}倍")
    if dist60h is not None:
        bits.append(f"距60日高{dist60h:+.1f}%")
    out["rank_note"] = f"{out['rank_tag']}｜" + "｜".join(bits) if bits else out["rank_tag"]
    return out


def _sort_signals(signals: list[dict[str, Any]], primary: str, rank_on: bool) -> None:
    """统一排序口径：阶段（启动优先）→ 主战法 → 排序权重 → 强度。

    Python sort 稳定，同分保持原顺序；rank_on=False 时等价于旧口径。
    """
    signals.sort(key=lambda s: (
        s.get("stage") == "trigger",
        bool(primary) and s.get("strategy") == primary,
        s.get("rank_score", 0) if rank_on else 0,
        s.get("strength", 0) or 0,
    ), reverse=True)


def afternoon_unaccepted_breakout(code: str, quote: dict[str, Any] | None) -> bool:
    """过滤午后炸板且明显离开涨停位、没有承接的买入候选。"""
    if not quote:
        return False
    stamp = str(quote.get("quote_time") or "")
    if len(stamp) != 14 or not stamp.isdigit() or stamp[8:12] < "1300":
        return False
    try:
        price = float(quote.get("price"))
        high = float(quote.get("high"))
        pre_close = float(quote.get("pre_close"))
    except (TypeError, ValueError):
        return False
    if min(price, high, pre_close) <= 0:
        return False
    limit = ds.limit_price(code, pre_close)
    touched = high >= limit * 0.995
    still_sealed = price >= limit * 0.995
    no_support = price <= high * 0.985
    return touched and not still_sealed and no_support


def _scan_one(code: str, name: str, rules: dict[str, Any],
              flows: dict[str, dict[str, float | str]],
              names: dict[str, str],
              enabled: dict[str, bool],
              mfilter: dict[str, Any] | None = None, eff: dict | None = None,
              quote: dict | None = None) -> list[dict[str, Any]] | None:
    """对单只候选股跑涨停回调 / 强势续攻战法，命中则补齐展示指标。

    受 enabled 开关控制（对应配置页「涨停回调」「强势续攻」），同一只票
    两个战法都命中时保留两条信号，由前端按战法区分。
    """
    if rules.get("screen_preview"):
        if not quote:
            return None
        name = quote.get("name") or name
        if not pass_filter(code, name, quote["price"], mfilter)[0] or "退" in name:
            return []
        if mfilter.get("turnover_max") and not 0 < (quote.get("turnover") or 0) <= mfilter["turnover_max"]:
            return []
        if not (enabled.get("涨停回调") or enabled.get("强势续攻")) and quote["change_pct"] < 5:
            return []
    hist = ds.stock_history(code, days=130)
    if hist is None or len(hist) < 40:
        return None
    if eff:
        hist = ds.scan_bars(hist, eff, quote or {})
        if hist is None:
            return None
    display_name = (quote or {}).get("name") or names.get(code) or name or code
    if mfilter and not pass_filter(code, display_name, hist.iloc[-1]["close"], mfilter)[0]:
        return []
    d = mainwave.scan_indicators(hist, code, display_name, quote)
    checks: list[tuple[str, Any]] = []
    if enabled.get("涨停回调", True):
        checks.append(("涨停回调", mainwave._strategy_limitup_pullback))
    if enabled.get("强势续攻", True):
        checks.append(("强势续攻", mainwave._strategy_strong_continue))
    if enabled.get("洗盘反包", True):
        checks.append(("洗盘反包", mainwave._strategy_wash_reversal))
    if not checks:
        return []

    hits: list[tuple[str, dict[str, Any]]] = []
    for sname, fn in checks:
        try:
            res = fn(d, rules)
        except Exception:  # noqa: BLE001
            continue
        if res.get("hit"):
            hits.append((sname, res))
    if not hits:
        return []

    # 午后炸板后离开日高至少1.5%，当前又未回封，视为无承接；不进入买入推荐。
    if afternoon_unaccepted_breakout(code, quote):
        return []

    # A杀过滤：近N个交易日内出现冲高跳水长上影的股票不碰
    if mfilter and mfilter.get("a_kill_skip_enabled", True) \
            and mainwave.recent_a_kill(d, mfilter):
        return []

    metrics = ds.enrich_market_metrics(code, hist, flows, names)
    # 换手率上限（2026-11-30 五年回测）：换手>8% 的组胜率 33.1%/均 +0.40%，
    # 明显劣于 ≤8% 组的 47.9%/+2.69%（分歧过大、承接差）。叠加大盘闸门后
    # 胜率 45.2%→49.2% 且累计收益不降反升，故默认 8%。0=不过滤。
    t_max = float((mfilter or {}).get("turnover_max", 0) or 0)
    if t_max > 0 and metrics.get("turnover") is not None:
        try:
            if float(metrics["turnover"]) > t_max:
                job = screen_state if rules.get("screen_preview") else state
                with job._lock:
                    job.turnover_filtered += 1
                return []
        except (TypeError, ValueError):
            pass
    # 换手率×量比四象限入场过滤（C1 温和放量反包=最差象限，回测 19% 胜率）
    if mfilter and mainwave.vp_combo_should_skip(metrics.get("turnover"),
                                                 metrics.get("volume_ratio"), mfilter):
        return []
    cur = d.iloc[-1]
    # 强势续攻量比上限过滤（2026-11-21 回测）：高位放量(量比过大)的强势续攻
    # 多为出货/追高，10月样本量比<3时大亏笔数-43%且妖股保留85.7%。
    # 默认0=不过滤；妖股模式建议设3.0。只过滤强势续攻，不动洗盘反包/涨停回调。
    max_vr = float(rules.get("strong_max_vol_ratio", 0) or 0)
    if max_vr > 0 and metrics.get("volume_ratio") is not None:
        vr_val = float(metrics["volume_ratio"])
        if vr_val > max_vr:
            hits = [(sn, rs) for sn, rs in hits if sn != "强势续攻"]
    out: list[dict[str, Any]] = []
    rank_on = bool((mfilter or {}).get("rank_sort_enabled", True))
    _rl = (mfilter or {}).get("rank_vol_lo")
    _rh = (mfilter or {}).get("rank_vol_hi")
    rank_lo = 0.7 if _rl is None else float(_rl)
    rank_hi = 1.0 if _rh is None else float(_rh)
    for sname, res in hits:
        stage = res.get("stage", "")
        stage_label = {"trigger": "放量启动", "watch": "观察中"}.get(stage, "")
        rk = _rank_profile(d, sname, rank_lo, rank_hi) if rank_on else {}
        out.append({
            "defense": res.get("defense"),
            **({"sealed": bool(cur["limit_up"]),
                "limit_price": ds.limit_price(code, quote["pre_close"])} if rules.get("screen_preview") else {}),
            "code": code,
            "name": metrics["name"] or display_name,
            "strategy": sname,
            "direction": "up",
            "stage": stage,
            "stage_label": stage_label,
            "date": str(cur["date"]),
            "quote_time": (quote or {}).get("quote_time"),
            "price": round(float(cur["close"]), 2),
            "change_pct": round(float(cur["pct_change"]), 2) if "pct_change" in d.columns else metrics.get("change_pct", 0),
            "volume_ratio": metrics["volume_ratio"],
            "turnover": metrics["turnover"],
            "net_inflow": metrics["net_inflow"],
            "inflow": metrics["inflow"],
            "outflow": metrics["outflow"],
            "reasons": res["reasons"],
            "signal": f"{sname}·{stage_label or '放量启动'}：" + " + ".join(res["reasons"]),
            "strength": res.get("strength", 0),
            # 排序权重（只影响展示顺序，不参与过滤）
            "rank_score": rk.get("rank_score", 0),
            "rank_tag": rk.get("rank_tag", "—"),
            "rank_note": rk.get("rank_note", ""),
            "vprev": rk.get("vprev"),
            "vr5": rk.get("vr5"),
            "dist60h": rk.get("dist60h"),
        })
    return out


def scan_market(push_time: str | None = None, workers: int = 8, *, screen: bool = False) -> dict[str, Any]:
    """执行一次全市场扫描，返回命中的放量启动/观察中信号。

    push_time: 触发时点标记（如 '14:00'），仅用于记录，不影响筛选。
    """
    return _run_scan(screen_state if screen else state, push_time, workers, screen)


def _run_scan(state: MarketScanState, push_time: str | None, workers: int, screen: bool):
    if screen and ds.effective_trading_date()["market_status"] != "trading":
        return {"success": False, "error": "非交易时段"}
    with state._lock:
        if state.running:
            return {"success": False, "error": "扫描进行中，请稍后", **state.snapshot()}
        state.running = True
        started = datetime.now(ZoneInfo("Asia/Shanghai"))
        t0 = time.time()

    def run() -> dict[str, Any]:
        cfg = effective_config()
        eff = ds.effective_trading_date()
        with state._lock:
            state.run_mode = cfg.run_mode
            state.config_key = scan_config_key(cfg)
            state.scan_date = eff["date"]
            state.scan_date_label = eff["label"]
            state.market_label = eff["market_label"]
            state.is_closed = eff["is_closed"]
            state.last_scan = started.replace(tzinfo=None).isoformat(timespec="seconds")
            state.last_saved_at = state.last_source = None
            state.signals = []
            state.scanned = state.candidates = state.filtered_out = state.turnover_filtered = 0
            state.filter_reasons = {}
            state.ignition = {}
            state.market_regime = {}
            state.note = "扫描未完成，请重试"
            state.outcome = "failed"
            state.warnings = []
        rules = cfg.strategy_rules.model_dump()
        # 大盘环境闸门（2026-11-21）：弱市暂停/减半开新仓，战法权重倾斜。
        # 强市：全部启用战法；弱市 pause：直接返回空机会；
        # 弱市 half：仅保留主战法「洗盘反包」，屏蔽强势续攻。
        regime = ds.market_regime(
            ma_period=cfg.market_regime.ma_period,
            slope_lookback=cfg.market_regime.slope_lookback,
            index_code=cfg.market_regime.index_code,
        )
        with state._lock:
            state.market_regime = regime
        regime_enabled = bool(cfg.market_regime.enabled)
        if regime_enabled and not regime.get("bull") and not regime.get("degraded"):
            if cfg.market_regime.weak_action == "pause":
                return {
                    "success": True, "paused_by_regime": True, "candidates": 0,
                    "scanned": 0, "signal_count": 0, "trigger_count": 0,
                    "watch_count": 0, "signals": [], "market_regime": regime,
                    "note": f"大盘弱势（{regime['label']}，指数{regime['close']}<MA20{regime['ma']}），已暂停开新仓",
                    **_date_fields(state),
                }
            # half：主战法优先，强势续攻仅强市开启
            if cfg.market_regime.strong_requires_bull:
                cfg.strategies.强势续攻 = False

        # 情绪点火闸门（2026-11-21 三个月全市场 2014 笔回测）：昨日涨停股今日
        # 涨幅中位数 ≥ 阈值视为「点火日」——点火日信号胜率 44.9%（基线 22.8%），
        # 非点火日追高信号系统性亏钱，暂停开新仓。妖股模式绕过（与弱市闸门同策略）。
        pool_ind_cnt: dict[str, int] = {}
        market_height_prev = None
        ignition: dict[str, Any] = {"ignited": False}
        prev = eff.get("previous_date") or ""
        prev_day = f"{prev[:4]}-{prev[4:6]}-{prev[6:]}" if prev else None
        if regime_enabled and regime.get("degraded"):
            state.warnings.append("大盘")
        if cfg.market_regime.ignition_enabled and cfg.run_mode != "monster":
            ignition = dict(ds.ignition_premium(eff["date"]))
            # 附带阈值与运行模式，供前端/通知层判断当前是否点火
            ignition["threshold"] = float(cfg.market_regime.ignition_threshold)
            if ignition.get("degraded") or ignition.get("median") is None:
                state.warnings.append("点火溢价")
            ignition["ignited"] = bool(
                not ignition.get("degraded") and ignition.get("median") is not None
                and float(ignition["median"]) >= float(cfg.market_regime.ignition_threshold)
            )
            # 炸板闸门（2026-11-25 全网因子研究）：昨日市场炸板率>阈值=资金分歧极大
            # （情绪冰点），即使溢价达标也不点火。全部由昨日K线计算，开盘前已知。
            # 回测（7-11月）：叠加后总收益+5.99→+8.36万，胜率51.8%→57.5%。
            if ignition.get("ignited") and cfg.market_regime.ignition_bomb_gate_enabled:
                try:
                    from . import replay as _rp
                    br = (_rp.market_sentiment().get(prev_day) or {}).get("bomb_rate")
                    if br is None:
                        state.warnings.append("炸板率")
                    br_max = float(cfg.market_regime.ignition_bomb_rate_max)
                    ignition["bomb_rate_prev"] = br
                    ignition["bomb_rate_max"] = br_max
                    if br is not None and br > br_max:
                        ignition["ignited"] = False
                        with state._lock:
                            state.ignition = ignition
                        return {
                            "success": True, "paused_by_ignition": True, "candidates": 0,
                            "scanned": 0, "signal_count": 0, "trigger_count": 0,
                            "watch_count": 0, "signals": [], "ignition": ignition,
                            "market_regime": regime,
                            "note": (f"炸板闸门：昨日市场炸板率 {br:.1f}% > {br_max:g}%，"
                                     f"资金分歧极大（情绪冰点），暂停开新仓"),
                            **_date_fields(state),
                        }
                except Exception:  # noqa: BLE001
                    state.warnings.append("炸板率")
        # 市场动量死区闸门（2026-11-28 动量回测）：等权全市场5日动量在阴跌区间
        # （-5~0%）时资金无动能，即使点火达标也大概率一日游——暂停开新仓。
        # 全部由昨日K线计算，开盘前已知。回测：过滤后改善约+1.58万（+20%）。
        if ignition.get("ignited") and cfg.market_regime.momentum_dead_zone_enabled:
            try:
                from . import replay as _rp2
                mom = _rp2.market_momentum(5).get(prev_day)
                if mom is None:
                    state.warnings.append("动量")
                lo_dz = float(cfg.market_regime.momentum_dead_low)
                hi_dz = float(cfg.market_regime.momentum_dead_high)
                ignition["market_momentum_prev"] = mom
                if mom is not None and lo_dz <= mom < hi_dz:
                    ignition["ignited"] = False
                    with state._lock:
                        state.ignition = ignition
                    return {
                        "success": True, "paused_by_ignition": True, "candidates": 0,
                        "scanned": 0, "signal_count": 0, "trigger_count": 0,
                        "watch_count": 0, "signals": [], "ignition": ignition,
                        "market_regime": regime,
                        "note": (f"动量死区：市场5日动量 {mom:+.2f}% 位于 {lo_dz:g}%~{hi_dz:g}%"
                                 f"阴跌区间（无动能），暂停开新仓"),
                        **_date_fields(state),
                    }
            except Exception:  # noqa: BLE001
                state.warnings.append("动量")
        # 广度档位（2026-11-22 阶段研究）：点火日当日涨停家数≥全仓档阈值(默认100)
        # = 普涨高潮，信号胜率82.7%；家数不足 = 修复反弹，胜率19.8% → 建议试错1/4仓。
        # 纯提示不拦截；硬拦截用 ignition_min_breadth。
        today_zt = None
        size_tier = None
        pool_ind_cnt: dict[str, int] = {}
        market_height_prev = None
        if ignition.get("ignited"):
            detail = []
            try:
                detail = ds.limit_up_pool_detail(eff["date"], ttl=300)
                today_zt = len(detail) if detail else None
            except Exception:  # noqa: BLE001
                today_zt = None
            if today_zt is None:
                state.warnings.append("涨停广度")
            tier_th = int(cfg.market_regime.ignition_tier_breadth or 100)
            ignition["tier_th"] = tier_th
            if today_zt is not None:
                size_tier = "full" if today_zt >= tier_th else "probe"
            # 置信档位数据（2026-11-25 因子研究）：
            # - 同板块当日涨停家数（板块效应，池内所属行业计数）
            # - 昨日市场最高连板高度（情绪高度，昨日K线即可知）
            # 高置信档 = 板块≥4 且 高度≥7 → 回测 86.6% 胜率（67笔/5个月）
            from collections import Counter as _Counter
            pool_ind_cnt = dict(_Counter(
                str(p.get("industry") or "").strip() for p in (detail or [])))
            try:
                from . import replay as _rp
                market_height_prev = (_rp.market_sentiment().get(prev_day) or {}).get("max_streak")
            except Exception:  # noqa: BLE001
                market_height_prev = None
            ignition["market_height_prev"] = market_height_prev
        ignition["today_zt"] = today_zt
        ignition["size_tier"] = size_tier
        ignition["size_tier_label"] = {"full": "全仓档(广度普涨)", "probe": "试错档(建议1/4仓)"}.get(
            size_tier, "档位未知(广度取数失败)")
        # 广度确认（2026-11-22 阶段研究）：点火∧当日涨停家数≥阈值(高潮)胜率82.7%，
        # 点火∧家数不足(修复反弹)仅14.6%——溢价高但广度不够多为一日游反弹
        breadth = int(cfg.market_regime.ignition_min_breadth or 0)
        if breadth > 0 and ignition.get("ignited"):
            ignition["min_breadth"] = breadth
            if today_zt is None or today_zt < breadth:
                ignition["ignited"] = False
                with state._lock:
                    state.ignition = ignition
                return {
                    "success": True, "paused_by_ignition": True, "candidates": 0,
                    "scanned": 0, "signal_count": 0, "trigger_count": 0,
                    "watch_count": 0, "signals": [], "ignition": ignition,
                    "market_regime": regime,
                    "note": "涨停广度数据缺失，暂停开新仓" if today_zt is None else (f"情绪点火但广度不足（今日涨停 {today_zt} 家 < {breadth}，"
                             f"中位溢价 {ignition.get('median'):+.2f}% 属修复反弹非高潮），暂停开新仓"),
                    **_date_fields(state),
                }
        with state._lock:
            state.ignition = ignition
        median = ignition.get("median")
        if not ignition.get("degraded") and median is not None \
                and float(median) < float(cfg.market_regime.ignition_threshold):
            return {
                "success": True, "paused_by_ignition": True, "candidates": 0,
                "scanned": 0, "signal_count": 0, "trigger_count": 0,
                "watch_count": 0, "signals": [], "ignition": ignition,
                "market_regime": regime,
                "note": (f"情绪未点火（{ignition.get('prev_date', '')} 涨停股今日中位溢价 "
                         f"{median:+.2f}% < {cfg.market_regime.ignition_threshold:g}%），暂停开新仓"),
                **_date_fields(state),
            }

        enabled = cfg.strategies.as_dict()
        if screen and enabled.get("洗盘反包"):
            # 反包首板可能从未进过涨停池。全市场先查批量报价，再为符合条件的股票加载日线。
            pool_names = ds.stock_code_names()
            raw_codes = [c for c in pool_names if _board_of(c) != "other"]
        else:
            raw_codes, pool_names, _ = ds.limit_up_pool_codes(
                days=int(rules.get("limitup_lookback", 20)), end_date=eff["date"]
            )
        if not raw_codes:
            return {
                "success": False, "error": f"{eff['label']} 涨停池数据不可用（数据源限流），稍后重试",
                "ignition": ignition,
                **_date_fields(state),
            }

        # 板块 / 价格筛选
        mfilter = cfg.market_filter.model_dump()
        codes: list[str] = []
        reasons: dict[str, int] = {}
        for code in raw_codes:
            ok, why = pass_filter(code, pool_names.get(code, code), None, mfilter)
            if ok:
                codes.append(code)
            else:
                reasons[why] = reasons.get(why, 0) + 1
        with state._lock:
            state.candidates = len(codes)
            state.filtered_out = len(raw_codes) - len(codes)
            state.filter_reasons = reasons

        if not codes:
            return {
                "success": True, "duration": 0, "candidates": 0, "scanned": 0,
                "signal_count": 0, "trigger_count": 0, "watch_count": 0,
                "signals": [], "filtered_out": state.filtered_out,
                "filter_reasons": reasons,
                "degraded": ds.cache.is_degraded("fund_flow_map"),
                **_date_fields(state),
            }

        flows = {} if screen else ds.fund_flow_map()
        names = ds.stock_code_names()
        if screen:
            rules["screen_preview"] = True

        quotes = {} if eff["is_closed"] else ds.fresh_quote_map(codes, eff["date"])
        signals: list[dict[str, Any]] = []
        unavailable = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_scan_one, code, pool_names.get(code, code), rules, flows, names, enabled,
                            mfilter, eff, quotes.get(code)): code
                for code in codes
            }
            for fut in as_completed(futures):
                try:
                    items = fut.result()
                    if items is None:
                        unavailable += 1
                    else:
                        signals.extend(items)
                except Exception:  # noqa: BLE001
                    unavailable += 1
                with state._lock:
                    state.scanned += 1
        if unavailable == len(codes):
            return {"success": False, "error": f"{eff['label']} 缺少有效行情或连续日线，请稍后重试", **_date_fields(state)}

        # 基本面关联与筛选（2026-11-25）：营收同比≥阈值的信号才推送（业绩缺失保留并标注）
        if getattr(cfg, "fundamental_filter", None) and cfg.fundamental_filter.enabled:
            def _earnings_map():
                def _load(date):
                    key = f"yjbb_{date}"
                    def fetch():
                        import akshare as _ak
                        df = _ak.stock_yjbb_em(date=date)
                        out = {}
                        for _, r in df.iterrows():
                            code = str(r.get("股票代码", "")).strip().zfill(6)
                            try:
                                rev = float(r.get("营业总收入-同比增长"))
                            except (TypeError, ValueError):
                                rev = None
                            try:
                                np_ = float(r.get("净利润-净利润"))
                            except (TypeError, ValueError):
                                np_ = None
                            out[code] = {"rev_yoy": rev, "profit": np_,
                                         "industry": str(r.get("所处行业", ""))}
                        return out or None
                    return ds.cache.get_or_fetch(key, 43200, fetch) or {}
                # 无未来函数：按数据交易日选择最新已披露财报（11-12月→三季报，其余→中报）
                mm = int(eff["date"][4:6])
                report_date = "20260930" if mm >= 10 else "20260630"
                return _load(report_date)
            fmap = _earnings_map()
            kept = []
            for s in signals:
                f = fmap.get(s["code"])
                if f:
                    s["rev_yoy"] = f.get("rev_yoy")
                    s["profit_pos"] = (f.get("profit") is not None and f.get("profit") > 0) or None
                    s["industry"] = f.get("industry") or s.get("industry")
                    if s["rev_yoy"] is not None and s["rev_yoy"] < cfg.fundamental_filter.min_rev_yoy:
                        continue            # 营收增速低于阈值 → 过滤
                kept.append(s)
            filtered_n = len(signals) - len(kept)
            signals = kept
            if filtered_n:
                print(f"[market_scan] 基本面过滤: 剔除营收增速<{cfg.fundamental_filter.min_rev_yoy:g}% 信号 {filtered_n} 条")

        # 洗盘反包为主战法：同级信号中优先展示（主战法加权排在前面）
        # 同级内再按「温和量 + 低位」排序权重打分（2026-11-30 涨停量能实证），
        # 只影响展示/推送顺序，不做过滤；开关关闭时 rank_score 不参与排序。
        primary = "洗盘反包" if cfg.market_regime.wash_primary else ""
        rank_on = bool(cfg.market_filter.rank_sort_enabled)
        _sort_signals(signals, primary, rank_on)
        # 每日信号上限：点火日信号可集中爆发（回测单日最多71只），随机等权
        # 抽签控制推送数量。不用强度排序挑选——回测证明强度Top反而更差。
        cap = int(cfg.market_filter.daily_signal_cap or 0)
        capped_note = ""
        if cap > 0 and len(signals) > cap:
            capped_note = f"信号 {len(signals)} 只超每日上限 {cap}，已随机等权抽取推送"
            signals = random.sample(signals, cap)
            # 抽签只决定「推哪些」，不该打乱「先看哪只」——抽完按同一口径重排
            _sort_signals(signals, primary, rank_on)
        # 置信档位（2026-11-25 因子研究）：高置信=同板块当日涨停≥4且昨日市场高度≥7板
        # （回测 86.6% 胜率，5个月67笔）；点火日全仓档普通=1x；广度不足=试错0.5x
        try:
            attach_confidence(signals, pool_ind_cnt, market_height_prev,
                              size_tier if ignition.get("ignited") else None)
        except Exception:  # noqa: BLE001
            pass
        # 通达信指标标记（昨日已完成的鬼手抄底/减仓等，供前端展示联动）
        try:
            latest = tdxwatch.latest_signals(block=False) if screen else tdxwatch.latest_signals()
            close_date = prev if eff.get("market_status") in ("trading", "lunch") else eff["date"]
            by_code = latest.get("signals", {}) if str(latest.get("date")).replace("-", "") == close_date else {}
            for s in signals:
                t = by_code.get(s.get("code")) or []
                s["tdx"] = t
        except Exception:  # noqa: BLE001
            pass
        duration = time.time() - t0
        return {
            "success": True,
            "time": state.last_scan,
            "duration": round(duration, 1),
            "candidates": len(codes),
            "scanned": state.scanned,
            "filtered_out": state.filtered_out,
            "filter_reasons": dict(state.filter_reasons),
            "turnover_filtered": state.turnover_filtered,
            "signal_count": len(signals),
            "trigger_count": sum(1 for s in signals if s["stage"] == "trigger"),
            "watch_count": sum(1 for s in signals if s["stage"] == "watch"),
            "strong_count": sum(1 for s in signals if s.get("strategy") == "强势续攻"),
            "pullback_count": sum(1 for s in signals if s.get("strategy") == "涨停回调"),
            "signals": signals,
            "capped_note": capped_note,
            "note": f"{unavailable} 只行情或日线不完整，已跳过" if unavailable else "",
            "market_regime": regime,
            "ignition": ignition,
            "degraded": ds.cache.is_degraded("fund_flow_map"),
            **_date_fields(state),
        }

    try:
        result = run()
        with state._lock:
            if result.get("success"):
                state.outcome = "paused" if result.get("paused_by_ignition") or result.get("paused_by_regime") else "complete"
            state.signals = result.get("signals", [])
            state.note = result.get("note") or result.get("error", "")
            state.last_duration = time.time() - t0
            if push_time and result.get("success"):
                state.last_times = (state.last_times + [push_time])[-10:]
        return result
    finally:
        with state._lock:
            state.running = False


def latest_signals() -> list[dict[str, Any]]:
    with state._lock:
        return list(state.signals)
