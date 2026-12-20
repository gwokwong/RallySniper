"""尾盘优选推荐（14:35 计算推送 + 15:38 明日候选版）。

回测依据（backtests/bt_tailpick.py，2021-01 ~ 2026-11，134411 样本）：
- 裸「涨幅 3-5%」尾盘买入是负期望：T+1 开盘中位 -0.09%、胜率 37.7%，
  T+5 中位 -0.71%；且趋势/量比等过滤都无法翻正。
- 结论：收益来源必须是策略命中（tdx 全市场信号），涨幅档只能当
  「可操作性约束」（防追高、防涨停买不进），不能当买入理由。
- 涨停封板档 T+1 开盘 +0.14% 看着好，但排队买不进，不参与。

推荐结构：
1. 策略池：昨日 tdx 全市场信号（鬼手买进A/鬼手抄底/鬼手买进B）∪
   池内主升浪信号，当日实时行情过滤（未封板、涨幅<9.5%、成交额≥2亿、
   非ST非北交所、非弱杂毛：板别缩放涨幅<2% 且成交额<5亿剔除——
   回测该画像 T+1 胜率全场最差 31%），按「信号强度 + 龙头加分」排序，
   最多 4 只；
2. 水下爆量低吸池（2026-12-19 新增，解决策略命中为 0 时无正期望票）：
   全市场快照按 dipwatch 回测规则筛「现价较昨收 -2%~+1.5% + 量比≥2.5
   + 现价≥分时均价 VWAP」；该口径 5 年 320 万样本当日 +3.65%/胜率 73%，
   纯水下（无量能确认）-0.41%/39% 属负期望陷阱。来源独立于 tdx，
   确保在策略空窗日也有可执行的正期望候选；
3. 技术补位：以上两池合计不足 TAILPICK_N 时从全市场快照按
   「3-5%+≤50元+量比」补，明确标注「技术补位·裸档负期望」，同样剔除弱杂毛；
4. ETF 建议（并入同一封邮件，不再单独发 14:45 预确认邮件）：
   - 资金分口径：可买入（中轨上、资金分≥60、未追高）/ 抄底（下轨区、
     资金分≥55）/ 持仓复核（跌破中轨）；
   - 预确认口径（交易时段并入）：现价≥上轨→收盘守住今晚确认买入、
     持仓现价<中轨→收盘不收回今晚确认卖出、±0.5% 临界观察。
   两口径按代码去重合并，重复的只保留一条并合并备注。

龙头加分依据（backtests/bt_tailpick_leader.py，5 年 42852 样本，T+1 开盘）：
- 「连板龙头」尾盘买入全场最差：昨日首板分歧 -0.21%/胜率28.3%、
  昨日连板≥2 分歧 -0.65%/25.7%、5日内≥2板 -0.33%/24.8%
  （对照 -0.09%/33.7%）→ 昨日封板一律降权（连板分歧重罚）；
- 「人气龙头」特征有正贡献：无涨停基因 & 成交额≥10亿 胜率 37.3%、
  ≥5亿 36.3%、当日强势 5-9.5% 段 36.9%（对照 33.7%）→
  成交额档加分、当日强势加分；
- 弱杂毛（<5亿 & <2%）胜率 31% 全场最差 → 硬滤；
- 当日热门板块成分加分（题材龙头属性；板块映射无法历史回测，只作轻加分）。

数据源全部复用现有模块：tdxwatch.latest_signals（15:14 已算好全市场）、
ds.spot_quote_map（腾讯批量按码，含量比/换手）、ds.stock_spot（全市场快照，
东财不通时新浪兜底）、etfwatch.status/fund_scan。发送后落盘
data/tailpick_<date>.json 供接口与前端展示。
"""
from __future__ import annotations

import json
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from . import datasource as ds
from . import mainwave, market_scan, notifications, notifier
from .config import load_config

STATE_DIR = Path(__file__).resolve().parents[1] / "data"

MIN_AMOUNT = 2e8          # 流动性下限（成交额，元）
PRICE_SOFT_MAX = 50.0     # 价格软上限（超出降权，不硬剔除）
# 可买入涨幅上限：主板涨停 10%、20cm 板等效按主板口径（用户约束"涨太多不买"，
# 20cm 板涨 12-15% 与主板涨停同等风险）。涨停附近（>9.5%）一律不买。
PCT_BUY_MAX = 9.5
TECH_PCT_LO, TECH_PCT_HI = 3.0, 5.0   # 技术补位首选档（回测最优非涨停档）
# 补位阶梯：首选 3-5% 不足时才用放宽档，全部标注负期望（仅观察，不作买入建议）
TECH_BANDS: tuple[tuple[float, float, str], ...] = (
    (3.0, 5.0, "核心"), (2.0, 3.0, "放宽"), (5.0, 7.0, "放宽"),
    (7.0, 9.5, "高波动"), (0.0, 2.0, "弱势"),
)
TAILPICK_N = 6              # 用户要更多候选自行筛选（2026-12-04 从 4 放大到 6）
# 水下爆量低吸：复用 dipwatch 正期望口径（5年320万样本 +3.65%/胜率73%）
DIP_SCAN_CAP = 48           # 快照初筛后送腾讯按码复核的上限（控制请求量）
# 放量突破回避（量价口诀全市场回测，reports/volume_price_maxims.py）：
# 收盘破前20日高点 + 量比≥2 → T+1 39.7%/−0.46%、验证段 36.7%/−1.10%，
# 显著弱于基线 45.5%/−0.149% → 三档统一剔除，仅作回避规则不作买点。
FAKE_BREAK_VR = 2.0
FAKE_BREAK_LOOKBACK = 20
# 量价齐升 + 周线向上 → 回避（reports/vp_weekly_backtest.py，5年全市场177万样本，
# 2026-12-20）：VP 当日 40.4%/−0.37%、W 43.0%/−0.33%，均弱于基线 44.0%/−0.23%；
# 两者叠加更差 38.5%/−0.63%（验证段 39.8%/−0.36%）。四种周线定义 + 多日价升量增
# 口径全部复现负期望 → 不把该组合当买点，三档统一作「放量追高」回避，write note。
VP_RISE_PCT = 2.0          # 量价齐升的当日涨幅门槛
VP_RISE_VR_MIN = 1.5       # 量比下限（与回测一致）
VP_RISE_VR_MAX = 3.0       # 量比上限（≥3 属天量天价另册回避）
WEEK_LOOKBACK_MIN = 12     # 周线 MA10 所需最少周数

SIGNAL_PRIORITY = {"鬼手买进A": 100, "鬼手抄底": 92, "鬼手买进B": 85}
SIGNAL_LABEL = {"鬼手买进A": "买进A", "鬼手抄底": "⭐鬼手抄底", "鬼手买进B": "买进B"}


def _board_allowed(code: str) -> bool:
    """按 market_filter 板块开关判断个股是否允许进入尾盘三档。

    2026-12-20 修复：此前 tailpick 三档只排除北交所（4/8/92 开头），
    kcb/cyb 开关完全未生效——用户关闭创业板后 301377 仍被推送，
    无对应交易权限导致无法操作。回归测试的极简 config 桩可能没有
    market_filter 字段，缺省放行（与北交所以外的默认行为一致）。
    """
    c = str(code).zfill(6)
    if c.startswith(("4", "8", "92")):  # 北交所恒排除（无权限/无回测样本）
        return False
    try:
        mf = getattr(load_config(), "market_filter", None)
    except Exception:  # noqa: BLE001
        mf = None
    if mf is None:
        return True
    if c.startswith(("688", "689")):
        return bool(getattr(mf, "kcb", True))
    if c.startswith(("300", "301")):
        return bool(getattr(mf, "cyb", True))
    if c.startswith(("60", "00")):
        return bool(getattr(mf, "main_board", True))
    return True


def _f(v: Any) -> float | None:
    try:
        f = float(v)
        return None if f != f else f  # NaN 过滤
    except (TypeError, ValueError):
        return None


def _scaled_pct(code: str, pct: float) -> float:
    """板别缩放涨幅：20cm 板折半到主板口径（与回测 scale 口径一致）。"""
    return pct / 2.0 if code.startswith(("300", "301", "688", "689")) else pct


def _is_weak_mao(code: str, pct: float, amount_yi: float) -> bool:
    """弱杂毛：板别缩放涨幅<2% 且成交额<5亿（回测 T+1 胜率 31%，全场最差段）。

    用户明确不要杂毛——该画像直接硬滤（两个池都生效）。
    """
    return _scaled_pct(code, pct) < 2.0 and amount_yi < 5.0


def hot_board_codes(top: int = 3, ttl: int = 900) -> set[str]:
    """当日最强行业/概念板块成分集合（题材龙头属性加分项）。

    任一数据源失败只损失加分项，返回已取得子集/空集，绝不阻塞选股主链。
    板块映射无法历史回测（5y K线无行业），故只作轻加分（+6）。
    """
    def fetch() -> list[str] | None:
        codes: set[str] = set()
        for boards_fn, cons_name in (
                (ds.industry_boards, "stock_board_industry_cons_em"),
                (ds.concept_boards, "stock_board_concept_cons_em")):
            try:
                df = boards_fn()
                if df is None or df.empty:
                    continue
                bcol = ("板块" if "板块" in df.columns
                        else ("板块名称" if "板块名称" in df.columns else None))
                if bcol is None or "涨跌幅" not in df.columns:
                    continue
                d2 = df.copy()
                d2["_pct"] = pd.to_numeric(d2["涨跌幅"], errors="coerce")
                d2 = d2.dropna(subset=["_pct"]).sort_values("_pct", ascending=False)
                found = ds.find_function(cons_name)
                if not found:
                    continue
                for bn in d2[bcol].head(top):
                    cdf = ds._safe_call(found[0], symbol=str(bn))
                    if cdf is None or cdf.empty:
                        continue
                    ccol = ("代码" if "代码" in cdf.columns
                            else ("code" if "code" in cdf.columns else None))
                    if ccol is None:
                        continue
                    codes |= {str(v).strip().zfill(6)[-6:] for v in cdf[ccol].head(200)}
            except Exception as exc:  # noqa: BLE001
                print(f"[tailpick] 热门板块成分失败: {str(exc)[:80]}")
        return sorted(codes) or None

    try:
        return set(ds.cache.get_or_fetch("tailpick_hot_boards", ttl, fetch) or [])
    except Exception:  # noqa: BLE001
        return set()


def yesterday_zt_streaks(ttl: int = 3600) -> dict[str, int]:
    """昨日涨停池 {code: 连板数}（分歧日降权用）。失败返回空 dict 不阻塞。"""
    def fetch() -> dict[str, int] | None:
        try:
            detail = ds.limit_up_pool_detail(ds.previous_trading_date(), ttl=3600)
        except Exception as exc:  # noqa: BLE001
            print(f"[tailpick] 昨日涨停池失败: {str(exc)[:80]}")
            return None
        return {d["code"]: int(d.get("streak") or 1) for d in (detail or [])} or None

    try:
        return ds.cache.get_or_fetch("tailpick_yzt", ttl, fetch) or {}
    except Exception:  # noqa: BLE001
        return {}


def leader_bonus(code: str, pct: float, amount_yi: float,
                 hot: set[str] | None, yzt: dict[str, int] | None) -> float:
    """龙头加分（权重依据 bt_tailpick_leader.py 回测，见模块 docstring）。

    人气龙头（大成交额/当日强势/热门题材）加分；昨日封板分歧降权
    （连板分歧重罚）。加分只影响排序，不改选股纪律。
    """
    s = 0.0
    if amount_yi >= 10:
        s += 6.0
    elif amount_yi >= 5:
        s += 3.0
    else:
        s -= 6.0
    sp = _scaled_pct(code, pct)
    if sp >= 5:
        s += 3.0
    elif sp < 2:
        s -= 4.0
    if hot and code in hot:
        s += 6.0
    if yzt:
        lb = yzt.get(code)
        if lb is not None:
            s -= 12.0 if lb >= 2 else 5.0
    return s


def _sealed(q: dict[str, Any], code: str) -> bool:
    """封板近似：涨幅达阈值且现价贴当日最高。"""
    pct, price, high = _f(q.get("change_pct")), _f(q.get("price")), _f(q.get("high"))
    if pct is None or price is None:
        return True  # 数据不全时按不可买处理
    thr = 19.7 if code.startswith(("300", "301", "688", "689")) else 9.7
    return bool(pct >= thr and high is not None and price >= high - 1e-6)


def _ok_name(name: str) -> bool:
    n = (name or "").upper()
    return "ST" not in n and "退" not in n


def strategy_candidates(hot: set[str] | None = None,
                        yzt: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """策略池：昨日 tdx 全市场信号 + 当日实时约束过滤（含弱杂毛硬滤 + 龙头排序）。"""
    from . import tdxwatch
    try:
        sig_all = tdxwatch.latest_signals()
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] tdx 信号不可用: {exc}")
        sig_all = {}
    eff = ds.effective_trading_date()
    expected = eff.get("previous_date") if eff.get("market_status") in ("trading", "lunch") else eff["date"]
    if str(sig_all.get("date")).replace("-", "") != expected.replace("-", ""):
        return []
    by_code: dict[str, dict[str, Any]] = sig_all.get("signals") or {}

    cand: dict[str, dict[str, Any]] = {}
    for code, hits in by_code.items():
        if code.startswith(("4", "8", "92")):  # 北交所不参与
            continue
        best = None
        for h in hits:
            if h["signal"] not in SIGNAL_PRIORITY:
                continue
            score = SIGNAL_PRIORITY[h["signal"]] - h.get("days_ago", 0) * 6
            if best is None or score > best["score"]:
                best = {"signal": h["signal"], "label": SIGNAL_LABEL[h["signal"]],
                        "days_ago": h.get("days_ago", 0), "score": score}
        if best:
            cand[code] = best
    if not cand:
        return []

    if hot is None:
        hot = hot_board_codes()
    if yzt is None:
        yzt = yesterday_zt_streaks()
    quotes = ds.fresh_quote_map(list(cand), eff["date"])
    out: list[dict[str, Any]] = []
    for code, sig in cand.items():
        q = quotes.get(code) or {}
        price, pct = _f(q.get("price")), _f(q.get("change_pct"))
        amt = _f(q.get("amount")) or 0
        name = str(q.get("name") or code)
        if not price or pct is None or not _ok_name(name):
            continue
        if pct < 0 or pct >= PCT_BUY_MAX:           # 未封板 + 不追涨停附近（20cm 同口径）
            continue
        if _sealed(q, code) or market_scan.afternoon_unaccepted_breakout(code, q):
            continue
        if amt < MIN_AMOUNT:
            continue
        amount_yi = round(amt / 1e8, 2)
        if _is_weak_mao(code, pct, amount_yi):      # 弱杂毛硬滤（用户不要杂毛）
            continue
        out.append({
            "code": code, "name": name, "price": price, "pct": round(pct, 2),
            "amount_yi": amount_yi, "quote_time": q.get("quote_time"),
            "vr": _f(q.get("volume_ratio")), "turnover": _f(q.get("turnover")),
            "signal": sig["label"], "days_ago": sig["days_ago"], "sig_score": sig["score"],
            "pool": "strategy", "price_pen": max(0.0, price / PRICE_SOFT_MAX - 1),
            "hot_board": bool(hot) and code in hot,
            "yzt_streak": (yzt or {}).get(code),
        })
        # 分歧强承接实时检测（用户定为核心买入标准）：现价收复开盘且盘中破过开盘
        # 质量分档沿用 bt_wzq_gate：脱离开盘≥3% 强加分，<1% 勉强收回不加分
        lo, op_ = _f(q.get("low")), _f(q.get("open"))
        if lo and op_ and lo < op_ <= price:
            gain = (price / op_ - 1) * 100
            if gain >= 3.0:
                out[-1]["absorb"], out[-1]["absorb_gain"] = "质量确认", round(gain, 2)
            elif gain >= 1.0:
                out[-1]["absorb"], out[-1]["absorb_gain"] = "强承接", round(gain, 2)
    for x in out:
        x["leader"] = leader_bonus(x["code"], x["pct"], x["amount_yi"], hot, yzt)
    # 信号分为主、龙头加分/量比/换手为辅、价格>50 降权；强承接为核心买入标准置顶加权
    out.sort(key=lambda x: (x["sig_score"] + x["leader"]
                            + min(x["vr"] or 1.0, 3.0) * 4
                            + (x["turnover"] or 0) * 0.5
                            - x["price_pen"] * 12
                            + (18 if x.get("absorb") == "质量确认" else
                               10 if x.get("absorb") == "强承接" else 0)),
             reverse=True)
    return out


def _large_low_turnover(amount: float, turnover: float | None) -> bool:
    # 换手率单位为百分数，以成交均价估算流通市值。缺失时不作拦截。
    return turnover is not None and 0 < turnover < 2 and amount * 100 / turnover >= 1000e8


def technical_candidates(exclude: set[str], limit: int = 24,
                         hot: set[str] | None = None,
                         yzt: dict[str, int] | None = None,
                         bands: tuple[tuple[float, float, str], ...] | None = None
                         ) -> list[dict[str, Any]]:
    """技术补位池：按涨幅档阶梯取候选，必须标注负期望。

    bands 默认仅核心 3-5% 档（回测最优非涨停档）；策略命中不足时调用方按需
    放宽到 2-3/5-7/7-9.5/0-2% 档——后者回测期望更差，只作用户自行筛选的
    观察池，绝不包装成买入建议。
    """
    try:
        df = ds.stock_spot()
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 全市场快照失败: {exc}")
        return []
    if df is None or df.empty:
        return []
    col = {"code": None, "name": None, "price": None, "pct": None,
           "amount": None, "turnover": None, "vr": None, "high": None}
    for c in df.columns:
        s = str(c)
        if s in ("代码",) or s.lower() == "code":
            col["code"] = c
        elif s in ("名称",):
            col["name"] = c
        elif s in ("最新价",):
            col["price"] = c
        elif s in ("涨跌幅",):
            col["pct"] = c
        elif s in ("成交额",):
            col["amount"] = c
        elif s in ("换手率",):
            col["turnover"] = c
        elif s in ("量比",):
            col["vr"] = c
        elif s in ("最高",):
            col["high"] = c
    if col["code"] is None or col["price"] is None or col["pct"] is None:
        return []

    out: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        code = str(row.get(col["code"]) or "")[-6:]
        if not code.isdigit() or code in exclude:
            continue
        if code.startswith(("4", "8", "92")) or code[0] in "48":
            continue
        name = str(row.get(col["name"]) or "")
        if not _ok_name(name):
            continue
        price, pct = _f(row.get(col["price"])), _f(row.get(col["pct"]))
        amt = _f(row.get(col["amount"])) or 0
        if not price or pct is None:
            continue
        band_priority, band_label = 99, "其他"
        for bi, (lo, hi, label) in enumerate(bands or ((TECH_PCT_LO, TECH_PCT_HI, "核心"),)):
            if lo <= pct < hi:
                band_priority, band_label = bi, label
                break
        if band_priority == 99:
            continue
        turnover = _f(row.get(col["turnover"])) if col["turnover"] else None
        if amt < MIN_AMOUNT or _large_low_turnover(amt, turnover):
            continue
        amount_yi = round(amt / 1e8, 2)
        if _is_weak_mao(code, pct, amount_yi):      # 弱杂毛硬滤（技术补位本就是负期望，杂毛加倍不推）
            continue
        high = _f(row.get(col["high"])) if col["high"] else None
        if high and price >= high - 1e-6 and pct >= 9.7:
            continue  # 封板
        out.append({
            "code": code, "name": name, "price": price, "pct": round(pct, 2),
            "amount_yi": amount_yi,
            "vr": _f(row.get(col["vr"])) if col["vr"] else None,
            "turnover": turnover,
            "signal": "技术补位", "days_ago": 0, "sig_score": 0,
            "pool": "technical", "band": band_label,
            "price_pen": max(0.0, price / PRICE_SOFT_MAX - 1),
            "hot_board": bool(hot) and code in hot,
            "yzt_streak": (yzt or {}).get(code),
        })
    for x in out:
        x["leader"] = leader_bonus(x["code"], x["pct"], x["amount_yi"], hot, yzt)
    def tech_key(x: dict[str, Any]) -> tuple[float, float]:
        band_idx = next((bi for bi, (lo, hi, _) in enumerate(
                         bands or ((TECH_PCT_LO, TECH_PCT_HI, "核心"),))
                         if lo <= x["pct"] < hi), 99)
        score = (x["leader"] + min(x["vr"] or 1.0, 3.0) * 4
                 + (x["turnover"] or 0) * 0.5 - x["price_pen"] * 12)
        return band_idx, -score

    out.sort(key=tech_key)   # 档位优先（核心在前），档内按龙头/量比/换手降序
    return out[:limit]


def underwater_candidates(exclude: set[str], limit: int = 6) -> list[dict[str, Any]]:
    """水下爆量低吸池：策略命中不足时的正期望来源（与 tdx 信号独立）。

    全市场快照初筛 -2%~+1.5% + 量比≥2.5 + 成交额≥2亿，再用腾讯按码快照
    调用 dipwatch._check 做精确档位与分时均价承接确认；纯水下无量能确认
    是 -0.41%/39% 的负期望陷阱，规则常量全部取自 dipwatch.RULES 单一来源。
    """
    from . import dipwatch
    try:
        df = ds.stock_spot()
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 水下低吸池快照失败: {exc}")
        return []
    if df is None or df.empty:
        return []
    cmap = {}
    for c in df.columns:
        s = str(c)
        if s in ("代码",) or s.lower() == "code":
            cmap["code"] = c
        elif s in ("名称",):
            cmap["name"] = c
        elif s in ("最新价",):
            cmap["price"] = c
        elif s in ("涨跌幅",):
            cmap["pct"] = c
        elif s in ("成交额",):
            cmap["amount"] = c
        elif s in ("量比",):
            cmap["vr"] = c
    if not {"code", "price", "pct"} <= set(cmap):
        return []

    lo = dipwatch.RULES["band_low"] * 100
    hi = dipwatch.RULES["band_high"] * 100
    vr_min = dipwatch.RULES["vr_min"]
    pre: list[tuple[float, str]] = []
    for _, row in df.iterrows():
        code = str(row.get(cmap["code"]) or "")[-6:]
        if not code.isdigit() or code.startswith(("4", "8", "92")) or code in exclude:
            continue
        name = str(row.get(cmap.get("name")) or "") if cmap.get("name") else code
        if not _ok_name(name):
            continue
        price, pct = _f(row.get(cmap["price"])), _f(row.get(cmap["pct"]))
        vr = _f(row.get(cmap["vr"])) if cmap.get("vr") else None
        amt = _f(row.get(cmap["amount"])) if cmap.get("amount") else 0
        if not price or pct is None or vr is None or (amt or 0) < MIN_AMOUNT:
            continue
        if not (lo <= pct <= hi) or vr < vr_min:
            continue
        pre.append((vr, code))
    pre.sort(reverse=True)  # 量比优先，爆量是分水岭
    codes = [c for _, c in pre[:DIP_SCAN_CAP]]
    if not codes:
        return []
    quotes = ds.spot_quote_map(codes)
    out: list[dict[str, Any]] = []
    for code in codes:
        q = dict(quotes.get(code) or {})
        q["code"] = code
        try:
            # 尾盘快照 amount 已接近全天，不再按盘中进度折算（tailpick 自有 MIN_AMOUNT 预筛）
            hit = dipwatch._check(code, q, enforce_liquidity=False)
        except Exception as exc:  # noqa: BLE001
            print(f"[tailpick] 水下低吸复核失败 {code}: {str(exc)[:60]}")
            continue
        if not hit:
            continue
        amt = _f(q.get("amount")) or 0
        if amt < MIN_AMOUNT:
            continue
        out.append({
            "code": code, "name": hit["name"], "price": hit["price"],
            "pct": hit["gain"], "amount_yi": round(amt / 1e8, 2),
            "vr": hit["volume_ratio"], "turnover": hit.get("turnover"),
            "quote_time": hit.get("quote_time"),
            "signal": "水下爆量低吸", "pool": "dip", "band": "正期望档",
            "days_ago": 0, "sig_score": 0, "price_pen": 0.0,
            "hot_board": False, "yzt_streak": None,
        })
    out.sort(key=lambda x: (x["vr"], x["amount_yi"]), reverse=True)
    return out[:limit]


def etf_advice() -> dict[str, list[dict[str, Any]]]:
    """ETF 尾盘建议：可买入 / 抄底 / 持仓复核。

    布林带直接从池内 K 线现算（昨日锚定 + 实时价），不依赖纸面状态的
    life_line——那只有信号触发后才写入，冷启动/盘后全是 None。
    """
    from . import etfwatch
    try:
        st = etfwatch.status()
        fs = etfwatch.fund_scan("pool", 50)
        bars = etfwatch._load_bars()
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] ETF 画像失败: {exc}")
        return {"buy": [], "dip": [], "review": []}
    pool = {p["code"]: p for p in (st.get("pool") or [])}
    funds = {f["code"]: f for f in (fs.get("items") or [])}

    d = ds.effective_trading_date()["date"]
    today = d if "-" in d else f"{d[:4]}-{d[4:6]}-{d[6:8]}"

    buy: list[dict[str, Any]] = []
    dip: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    for code, p in pool.items():
        f = funds.get(code) or {}
        live = _f(f.get("price"))
        score, pct = _f(f.get("score")), _f(f.get("pct"))
        in_pos = bool(p.get("in_position"))
        if live is None:
            continue
        df = bars.get(code)
        if df is None or len(df) < 25:
            continue
        hist = df[df["date"].astype(str).str[:10] < today]
        if len(hist) < 20:
            continue
        c = hist["close"].astype(float)
        mid = float(c.rolling(20).mean().iloc[-1])
        sd = float(c.rolling(20).std(ddof=0).iloc[-1])
        up = mid + 2 * sd
        low = mid - 2 * sd
        z20 = (live - mid) / sd if sd > 0 else 0.0
        if in_pos:
            if live < mid:
                review.append({"code": code, "name": p.get("name"), "price": live,
                               "life": mid, "pct": pct,
                               "note": f"现价已在中轨下方（{mid:.3f}），收盘复核不收回 → 卖出"})
            continue
        if score is not None and score >= 60 and z20 <= 1.8 and (pct is None or pct <= 6.5) \
                and live >= mid:
            buy.append({"code": code, "name": p.get("name"), "price": live,
                        "life": mid, "score": score, "pct": pct,
                        "net_in_yi": f.get("net_in_yi"),
                        "note": f"中轨上方（{mid:.3f}）+ 资金分{score:g}，尾盘/次日可买"})
        elif z20 <= -1.5 or (pct is not None and pct <= -3):
            if score is None or score >= 55:
                dip.append({"code": code, "name": p.get("name"), "price": live,
                            "life": mid, "score": score, "pct": pct,
                            "z20": round(z20, 2),
                            "note": f"下轨区（z20={z20:.2f}，下轨{low:.3f}）"
                                    f"+ 资金分{score if score is not None else '--'}，分批建仓/等企稳"})
    buy.sort(key=lambda x: -(x.get("score") or 0))
    dip.sort(key=lambda x: (x.get("z20") if x.get("z20") is not None else 0))
    return {"buy": buy[:4], "dip": dip[:4], "review": review[:4]}


def _etf_pre() -> dict[str, list]:
    """预确认口径（上轨/中轨确认预告）：静默计算并入尾盘邮件，不单独推送。

    原来是 14:45 独立邮件（etfwatch.etf_preconfirm），用户要求并入同一封
    尾盘优选邮件——提前 10 分钟拿到同样的预告，少收一封邮件。
    silent=True 只算不推；页面预览 GET /api/etf/preconfirm 不受影响。
    """
    try:
        from . import etfwatch
        r = etfwatch.etf_preconfirm(silent=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] ETF 预确认计算失败: {exc}")
        return {"buy": [], "sell": [], "near": []}
    if not r.get("success"):
        return {"buy": [], "sell": [], "near": []}
    return {"buy": list(r.get("buy") or []), "sell": list(r.get("sell") or []),
            "near": list(r.get("near") or [])}


def _trading() -> bool:
    """仅交易时段并入预确认口径——15:38 明日候选邮件在收盘后发，
    「若收盘守住」的措辞已失效，且 15:20 收盘复核邮件已有最终信号。"""
    try:
        return ds.market_status()["status"] == "trading"
    except Exception:  # noqa: BLE001
        return False


def _blocked_buy_codes(trade_date: str) -> set[str]:
    """持仓或当天已触发卖出提醒的股票，不再进入买入精选。"""
    from . import sellwatch
    day = str(trade_date).replace("-", "")[:8]
    cfg = load_config()
    codes = {str(code).zfill(6) for code in getattr(cfg, "holdings", [])}
    codes.update(
        str(s.get("code", "")).zfill(6)
        for s in sellwatch.latest()
        if s.get("level") != "观察" and str(s.get("date", "")).replace("-", "")[:8] == day and s.get("code")
    )
    return codes


def _mark_box_top(stocks: list[dict[str, Any]], trade_date: str, fetch: bool = False) -> None:
    """标注前20日窄箱体上沿未突破，不参与筛选或排序。"""
    day = str(trade_date).replace("-", "")[:8]
    for stock in stocks:
        if stock.get("box_top_note"):
            continue
        price = _f(stock.get("price"))
        if not price or not math.isfinite(price):
            continue
        try:
            path = STATE_DIR / "kline_cache" / f"{stock['code']}.csv"
            hist = ds.stock_history(stock["code"], days=40) if fetch else None
            if hist is None and path.exists():
                hist = pd.read_csv(path)
            if hist is None or hist.empty:
                continue
            dates = hist["date"].astype(str).str[:10].str.replace("-", "", regex=False)
            bars = hist[dates < day].sort_values("date").tail(20)
            if len(bars) < 20:
                continue
            values = bars[["high", "low", "close"]].to_numpy(dtype=float)
            if not all(math.isfinite(value) and value > 0 for value in values.flat):
                continue
            top, bottom = float(bars.high.max()), float(bars.low.min())
            drift = float(bars.close.iloc[10:].mean() / bars.close.iloc[:10].mean() - 1)
            if top / bottom - 1 > .20 or abs(drift) > .05 or not top * .97 <= price <= top:
                continue
            stock["box_top_note"] = (f"⚠ 箱体上沿·未突破｜箱顶 {top:.2f} 元"
                                     f"，距箱顶 {(top / price - 1) * 100:.2f}%")
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _is_fake_breakout(code: str, price: Any, vr: Any, trade_date: str,
                      hist: pd.DataFrame | None = None) -> bool:
    """放量突破回避：现价破前20日高点 + 量比≥2 → 判为假突破，不接。

    口径与 reports/volume_price_maxims.py「放量突破」一致：
    - brk20 = 收盘价 > 前 20 日（不含当日）最高价的最大值；
    - R = 当日量 / 前 5 日均量 ≥ 2.0（尾盘快照量比≈全天量比，现价≈收盘价）。
    历史不足 20 根、数值异常或文件缺失一律放行（宁可漏拦不可误杀可交易票），
    命中的票由 compose 汇总进邮件 note，不做静默过滤。
    """
    p, v = _f(price), _f(vr)
    if not p or not math.isfinite(p) or v is None or v < FAKE_BREAK_VR:
        return False
    try:
        if hist is None:
            path = STATE_DIR / "kline_cache" / f"{code}.csv"
            if not path.exists():
                return False
            hist = pd.read_csv(path)
        dates = hist["date"].astype(str).str[:10].str.replace("-", "", regex=False)
        day = str(trade_date).replace("-", "")[:8]
        bars = hist[dates < day].sort_values("date").tail(FAKE_BREAK_LOOKBACK)
        if len(bars) < FAKE_BREAK_LOOKBACK:
            return False
        highs = bars["high"].to_numpy(dtype=float)
        if not all(math.isfinite(x) and x > 0 for x in highs):
            return False
        return p > float(highs.max())
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _is_vp_weekly_chase(code: str, pct: Any, vr: Any, trade_date: str,
                        hist: pd.DataFrame | None = None) -> bool:
    """放量追高回避：量价齐升(涨幅≥2% 且 量比1.5~3) + 周线向上 → 剔除。

    口径与 reports/vp_weekly_backtest.py 一致（5年177万样本，训练+验证双负）：
    - 量价齐升当日 T+1 40.4%/−0.37%、周线向上 43.0%/−0.33%，
      组合 38.5%/−0.63%，均弱于基线 44.0%/−0.23%；
    - 周线向上 = 上一完成周收盘 > 周MA5 且 MA5>MA10 且 MA5 较前周上行，
      只用已完成周：信号日所在周（可能未完成）显式剔除，无未来函数。
    - 与「放量突破」(_is_fake_breakout)互补：后者管破20日高+量比≥2，
      本规则管周线趋势中的持续放量拉升；两者命中任一即回避。
    历史不足/数值异常/文件缺失一律放行（宁可漏拦不可误杀可交易票）。
    """
    p, v = _f(pct), _f(vr)
    if not p or not math.isfinite(p) or p < VP_RISE_PCT:
        return False
    if v is None or not math.isfinite(v) or not (VP_RISE_VR_MIN <= v <= VP_RISE_VR_MAX):
        return False
    try:
        if hist is None:
            path = STATE_DIR / "kline_cache" / f"{code}.csv"
            if not path.exists():
                return False
            hist = pd.read_csv(path)
        dates = hist["date"].astype(str).str[:10]
        day = str(trade_date).replace("-", "")[:8]
        day_dash = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
        h = hist[dates < day_dash].sort_values("date")
        # 按 ISO 周聚合，最后一周（可能未完成）不计入 → 只用已完成周
        dt = pd.to_datetime(h["date"].astype(str).str[:10])
        iso = dt.dt.isocalendar()
        wkeys = iso.year.astype(str) + "-W" + iso.week.astype(str).str.zfill(2)
        wclose = h.assign(_wk=wkeys.values).groupby("_wk", sort=True)["close"].last()
        # 显式剔除信号日所在周（未完成周），只用已完成周（与回测口径一致，防未来函数）
        cur_iso = pd.Timestamp(day_dash).isocalendar()
        cur_wk = f"{cur_iso.year}-W{cur_iso.week:02d}"
        if cur_wk in wclose.index:
            wclose = wclose.drop(index=cur_wk)
        if len(wclose) < WEEK_LOOKBACK_MIN:
            return False
        wc = wclose.to_numpy(dtype=float)
        if not all(math.isfinite(x) and x > 0 for x in wc[-11:]):
            return False
        ma5 = float(wc[-5:].mean())
        ma10 = float(wc[-10:].mean())
        ma5_prev = float(wc[-6:-1].mean())
        return bool(wc[-1] > ma5 and ma5 > ma10 and ma5 > ma5_prev)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _guishou_visibility_note(today: str, picked: list[dict[str, Any]]) -> str:
    """鬼手抄底信号可见性：本轮扫描到几只、进池几只、其余为何没进（不静默）。

    用户反馈「鬼手抄底指标要在尾盘优化里给我出现」。鬼手抄底早已是策略池
    第二优先级信号，但邮件里简写成「抄底」难以辨认，且大量信号当日涨停/
    创业板权限关闭被静默过滤。这里把命中与未命中原因显式写进 note。
    """
    from . import tdxwatch
    try:
        sig = tdxwatch.latest_signals()
        if str(sig.get("date", "")).replace("-", "") not in (today.replace("-", ""),
                                                             str(ds.effective_trading_date().get(
                                                                 "previous_date", "")).replace("-", "")):
            return ""
        by_code = sig.get("signals") or {}
        gs = {c: next((h.get("days_ago", 0) for h in hits
                       if h.get("signal") == "鬼手抄底"), None)
              for c, hits in by_code.items()
              if any(h.get("signal") == "鬼手抄底" for h in hits)}
        if not gs:
            return ""
        in_pool = {s["code"] for s in picked if "鬼手抄底" in str(s.get("signal", ""))}
        same_day = sum(1 for d in gs.values() if d == 0)
        # 未进池的逐只给原因（复用 spot 缓存，失败降级为「实时约束未达标」）
        quotes: dict[str, dict[str, Any]] = {}
        try:
            quotes = ds.spot_quote_map(list(gs))
        except Exception:  # noqa: BLE001
            pass
        missed: list[str] = []
        for code, days_ago in gs.items():
            if code in in_pool:
                continue
            if not _board_allowed(code):
                why = "板块权限关闭"
            else:
                q = quotes.get(code) or {}
                pct = _f(q.get("change_pct"))
                amt = _f(q.get("amount")) or 0
                if pct is not None and pct >= PCT_BUY_MAX:
                    why = "涨停/涨幅超限"
                elif pct is not None and pct < 0:
                    why = "当日翻绿/信号分歧"
                elif amt and amt < MIN_AMOUNT:
                    why = "成交额不足"
                elif days_ago and days_ago > 0:
                    why = f"{days_ago}日前信号已衰减"
                else:
                    why = "实时约束未达标"
            missed.append(f"{code}({why})")
        parts = [f"本轮扫描到 {len(gs)} 只（当日 {same_day} 只）",
                 f"已进入候选 {len(in_pool)} 只"]
        if missed:
            parts.append("未进 " + "/".join(missed[:12]) + ("…" if len(missed) > 12 else ""))
        return ("（⭐鬼手抄底信号：" + "；".join(parts)
                + "。回测：小市值<2亿双段正 87%/+5.7%、≥10亿验证段转负，仅小仓试错）")
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 鬼手抄底可见性统计失败: {str(exc)[:60]}")
        return ""


def compose(label: str) -> dict[str, Any] | None:
    """合成推荐结果（不推送）。返回 None 表示无可发内容。"""
    today = ds.effective_trading_date()["date"]
    today = today if "-" in today else f"{today[:4]}-{today[4:6]}-{today[6:8]}"
    blocked_codes = _blocked_buy_codes(today)
    hot, yzt = hot_board_codes(), yesterday_zt_streaks()
    # 放量突破回避 + 量价齐升周线向上回避：三档统一剔除，命中写进 note（不静默过滤）。
    fake_hits: list[str] = []
    fake_codes: set[str] = set()
    chase_hits: list[str] = []
    chase_codes: set[str] = set()
    board_hits: list[str] = []   # 板块权限过滤（kcb/cyb/bj）

    def _drop_board(s: dict[str, Any]) -> bool:
        if not _board_allowed(s["code"]):
            board_hits.append(f"{s.get('name') or s['code']}({s['code']})")
            return True
        return False

    def _drop_fake(s: dict[str, Any]) -> bool:
        if _is_fake_breakout(s["code"], s.get("price"), s.get("vr"), today):
            fake_hits.append(f"{s.get('name') or s['code']}({s['code']})")
            fake_codes.add(s["code"])
            return True
        return False

    cfg = load_config()
    # 回归测试的极简 config 桩可能没有 scan 字段；缺省开启（与真实配置一致）
    vpw_on = bool(getattr(getattr(cfg, "scan", None), "vp_weekly_avoid_enabled", True))

    def _drop_chase(s: dict[str, Any]) -> bool:
        if vpw_on and _is_vp_weekly_chase(s["code"], s.get("pct"), s.get("vr"), today):
            chase_hits.append(f"{s.get('name') or s['code']}({s['code']})")
            chase_codes.add(s["code"])
            return True
        return False

    strat = [s for s in strategy_candidates(hot=hot, yzt=yzt)
             if str(s.get("code", "")).zfill(6) not in blocked_codes
             and not _drop_board(s) and not _drop_fake(s) and not _drop_chase(s)]
    picked = strat[:TAILPICK_N]
    # 水下爆量低吸：独立于 tdx 的正期望来源，策略空窗日也能给出可执行票。
    dip_list: list[dict[str, Any]] = []
    if len(picked) < TAILPICK_N:
        dip_list = underwater_candidates(
            exclude=blocked_codes | fake_codes | chase_codes | {x["code"] for x in picked},
            limit=TAILPICK_N - len(picked))
        dip_list = [s for s in dip_list if not _drop_board(s) and not _drop_fake(s) and not _drop_chase(s)]
        picked += dip_list
    tech_note = ""
    if len(picked) < TAILPICK_N:
        # 阶梯补位：先 3-5% 核心档，不足再逐档放宽（期望更差），全部仅作观察。
        # 用户要更多标的自行筛选；但绝不把负期望档包装成买入建议。
        filled: list[str] = []
        tech_total = 0
        for lo, hi, band in TECH_BANDS:
            need = TAILPICK_N - len(picked)
            if need <= 0:
                break
            tech = technical_candidates(
                exclude=blocked_codes | fake_codes | chase_codes | {x["code"] for x in picked},
                hot=hot, yzt=yzt, bands=((lo, hi, band),), limit=max(need, 24))
            # 全市场榜只做初筛，发信前按带时间的行情复核档位与成交额。
            quotes = ds.fresh_quote_map([x["code"] for x in tech], today)
            added = []
            for x in tech:
                q = quotes.get(x["code"])
                if not q or not lo <= q["change_pct"] < hi or (q.get("amount") or 0) < MIN_AMOUNT:
                    continue
                if _large_low_turnover(q["amount"], _f(q.get("turnover"))):
                    continue
                amount_yi = round(q["amount"] / 1e8, 2)
                if _is_weak_mao(x["code"], q["change_pct"], amount_yi) or _sealed(q, x["code"]):
                    continue
                if market_scan.afternoon_unaccepted_breakout(x["code"], q):
                    continue
                cand = {**x, "price": q["price"], "pct": q["change_pct"], "amount_yi": amount_yi,
                        "vr": q.get("volume_ratio"), "turnover": q.get("turnover"),
                        "quote_time": q["quote_time"]}
                if _drop_board(cand) or _drop_fake(cand) or _drop_chase(cand):
                    continue
                added.append(cand)
                if len(added) == need:
                    break
            if not added:
                continue
            picked += added
            tech_total += len(added)
            filled.append(f"{band}档{len(added)}只")
        if filled:
            tech_note = (f"\n（其中 {tech_total} 只为技术补位：{'/'.join(filled)}；"
                         "裸涨幅档回测 T+1 中位 -0.09%~-0.39%，负期望，仅作观察）")
    # 标注层（2026-12-20 扩展，全部只标注不拦截）：
    # ①「等确认不等便宜」（reports/zt_pullback_fanbao_confirm.py）：技术补位票上涨
    #   战法 watch 阶段 → "待反包确认"，不给买入暗示；
    # ② 下跌离场信号（双线死叉/生命线破位等）trigger 级 → 行内 ⚠️（000815 教训：
    #   下跌趋势票以技术补位出现时，页面此前无任何矛盾提示）；
    # ③ 鬼手减仓（tdx 当日）→ 行内卖出警示透传（此前只在 tdx 推送里，尾盘页看不到）；
    # ④ 鬼手抄底大额档（≥10亿）→ 行内"回测转负"提示（此前只在 scheduler 推送文案）。
    from . import tdxwatch as _tw
    try:
        tdx_sig = _tw.latest_signals() or {}
    except Exception:
        tdx_sig = {}
    tdx_today = str(tdx_sig.get("date", "")).replace("-", "") == today.replace("-", "")
    tdx_by_code = (tdx_sig.get("signals") or {}) if tdx_today else {}
    for s in picked:
        notes: list[str] = []
        try:
            sigs = mainwave.analyze_stock(s["code"], {}, None)
        except Exception:
            sigs = []
        if s.get("pool") == "technical":
            up_watch = [x["strategy"] for x in sigs
                        if x.get("direction") == "up" and x.get("stage") == "watch"]
            if up_watch:
                s["fanbao_note"] = "、".join(up_watch) + "观察中·待反包确认（未确认不买）"
        downs = [x["strategy"] for x in sigs
                 if x.get("direction") == "down" and x.get("stage") == "trigger"]
        if downs:
            notes.append("⚠️下跌信号:" + "、".join(downs) + "（离场警示·不宜新买）")
        for h in tdx_by_code.get(s["code"]) or []:
            sig_name = h.get("signal") or ""
            if sig_name == "鬼手减仓" and not h.get("days_ago"):
                notes.append("⚠️鬼手减仓（卖出预警·当日有效）")
            elif sig_name == "鬼手抄底" and h.get("amt_tier") == "大":
                notes.append("⚠️大额档≥10亿回测转负·仅小仓试错")
        if notes:
            s["conflict_note"] = "；".join(notes)
    _mark_box_top(picked, today, fetch=True)
    etf = etf_advice()
    pre = _etf_pre() if _trading() else {"buy": [], "sell": [], "near": []}
    # 修复：无个股候选但 ETF 有建议时也要发——原来直接 return None 会把
    # ETF 尾盘建议整段吞掉（用户以为"今天没有建议"）。
    if not picked:
        has_etf = bool(etf["buy"] or etf["dip"] or etf["review"]
                       or pre["buy"] or pre["sell"] or pre["near"])
        if not has_etf:
            return None
        tech_note = ""
    fake_note = (f"\n（放量突破回避：剔除 {len(fake_hits)} 只——{'/'.join(fake_hits)}；"
                 "回测 T+1 39.7%/−0.46%、验证段 36.7%/−1.10%，弱于基线 45.5%/−0.149%）"
                 ) if fake_hits else ""
    chase_note = (f"\n（量价齐升+周线向上回避：剔除 {len(chase_hits)} 只——{'/'.join(chase_hits)}；"
                  "5年177万样本回测，量价齐升 40.4%/−0.37%、周线向上 43.0%/−0.33%、"
                  "组合 38.5%/−0.63%，均弱于基线 44.0%/−0.23%——放量追高为负期望，不作买点）"
                  ) if chase_hits else ""
    board_note = (f"\n（板块权限过滤：剔除 {len(board_hits)} 只——{'/'.join(board_hits)}；"
                  "按配置 market_filter 的 kcb/cyb/bj 开关，无交易权限的板块不推送）"
                  ) if board_hits else ""
    guishou_note = _guishou_visibility_note(today, picked)
    return {"date": today, "label": label, "stocks": picked,
            "n_strat": len([s for s in picked if s.get("pool") == "strategy"]),
            "n_dip": len(dip_list),
            "n_tech": len([s for s in picked if s.get("pool") == "technical"]),
            "tech_note": tech_note, "fake_note": fake_note,
            "chase_note": chase_note, "board_note": board_note,
            "guishou_note": guishou_note,
            "etf": etf, "etf_pre": pre}


def _stock_line(s: dict[str, Any]) -> str:
    """单只候选行（策略命中与技术补位共用）。"""
    lead = ""
    if s.get("box_top_note"):
        lead += f"｜{s['box_top_note']}"
    if s.get("absorb"):
        lead += f"·⭐强承接{s['absorb']}(脱离开盘{s['absorb_gain']}%)"
    if s.get("hot_board"):
        lead += "·热门题材"
    ys = s.get("yzt_streak")
    if ys:
        lead += f"·昨日{'%d连板' % ys if ys >= 2 else '涨停'}分歧"
    stamp = s.get("quote_time")
    when = f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:]} " if stamp else ""
    band_tag = ("·仅观察·负期望" if s["pool"] == "technical"
                else (f"·{s.get('band', '核心')}档" if s.get("band") else ""))
    if s.get("fanbao_note"):
        lead += f"｜{s['fanbao_note']}"
    if s.get("conflict_note"):
        lead += f"｜{s['conflict_note']}"
    return (f"\n- {s['name']}({s['code']}) {when}扫描价 {s['price']}（{s['pct']:+.2f}%）"
            f"｜信号 {s['signal']}"
            + (f"·{s['days_ago']}日前" if s.get("days_ago") else "")
            + f"｜成交额 {s['amount_yi']}亿"
            + (f"｜量比 {s['vr']:.1f}" if s.get("vr") else "")
            + lead + band_tag)


def push(label: str = "尾盘") -> dict[str, Any]:
    """计算 + 推送 + 落盘。个股与 ETF 建议合并为一封邮件。"""
    cfg = load_config()
    r = compose(label)
    if not r:
        return {"success": False, "reason": "无候选"}
    stocks, etf = r["stocks"], r["etf"]
    pre = r.get("etf_pre") or {"buy": [], "sell": [], "near": []}

    # --- ETF 两口径去重合并：资金分口径（etf_advice）∪ 预确认口径（etf_pre）---
    pre_buy = {t[0]: t for t in (pre.get("buy") or [])}      # (code, name, live, up)
    pre_sell = {t[0]: t for t in (pre.get("sell") or [])}    # (code, name, live, mid)
    pre_near = {t[0]: t for t in (pre.get("near") or [])}    # (code, name, live, mid, up)

    buy_lines: list[str] = []
    for x in etf["buy"]:
        note = x["note"]
        pb = pre_buy.pop(x["code"], None)
        if pb:
            note += f"；且已站上上轨{pb[3]:.3f}（收盘守住→今晚确认买入，明日执行）"
        pre_near.pop(x["code"], None)
        buy_lines.append(
            f"- {x['name']}({x['code']}) {x['price']:.3f}"
            f"｜资金分 {x['score']:g}"
            + (f"｜主力净流入 {x['net_in_yi']:.1f}亿" if x.get("net_in_yi") is not None else "")
            + f"｜{note}")
    for c, n, p, u in pre_buy.values():
        buy_lines.append(f"- {n}({c}) {p:.3f}｜现价≥上轨{u:.3f}，"
                         "收盘守住→今晚确认买入（明日执行）")

    dip_lines = []
    for x in etf["dip"]:
        pre_near.pop(x["code"], None)
        dip_lines.append(f"- {x['name']}({x['code']}) {x['price']:.3f}（{x['pct']:+.2f}%）｜{x['note']}")

    rev_lines: list[str] = []
    for x in etf["review"]:
        note = x["note"]
        ps = pre_sell.pop(x["code"], None)
        if ps:
            note += "；收盘不收回→今晚确认卖出"
        pre_near.pop(x["code"], None)
        rev_lines.append(f"- {x['name']}({x['code']}) {x['price']:.3f}｜{note}")
    for c, n, p, m in pre_sell.values():
        rev_lines.append(f"- {n}({c}) 现价{p:.3f}＜中轨{m:.3f}，收盘不收回→今晚确认卖出")

    near_lines = [f"- {n}({c}) {p:.3f}｜中轨{m:.3f}/上轨{u:.3f}（±0.5% 临界，收盘定方向）"
                  for c, n, p, m, u in pre_near.values()]

    title = (f"【{label}优选 {r['date']}】个股 策略{r.get('n_strat', 0)}"
             f"+低吸{r.get('n_dip', 0)}+补位{r.get('n_tech', 0)} 只 / "
             f"ETF 买 {len(buy_lines)} 抄底 {len(dip_lines)} "
             f"复核 {len(rev_lines)} 临界 {len(near_lines)}")
    body = ""
    if stocks:
        strat_list = [s for s in stocks if s["pool"] == "strategy"]
        dip_picks = [s for s in stocks if s["pool"] == "dip"]
        tech_list = [s for s in stocks if s["pool"] == "technical"]
        body += f"\n【个股·策略命中 {len(strat_list)} 只】正期望来源，可小仓试错"
        for s in strat_list:
            body += _stock_line(s)
        if dip_picks:
            body += (f"\n\n【个股·水下爆量低吸 {len(dip_picks)} 只（可执行，收盘前确认）】"
                     "回测口径：-2%~+1.5% + 量比≥2.5 + 站上分时均价，"
                     "5年320万样本当日 +3.65%/胜率73%；纯水下无量能为负期望陷阱")
            for s in dip_picks:
                body += _stock_line(s)
        if tech_list:
            body += (f"\n\n【个股·技术补位 {len(tech_list)} 只（仅观察，非买入建议）】"
                     "裸涨幅档回测 T+1 中位 -0.09%~-0.39%，负期望；"
                     "涨停缩量回踩对照回测（5年全市场）：回踩途中提前潜伏 T+2 -0.00%（验证段）≈白忙，"
                     "等放量反包确认 46.5%/+0.24%——未出现反包确认前只观察不动手")
            for s in tech_list:
                body += _stock_line(s)
        body += ("\n\n回测警示：裸涨幅档尾盘买入为负期望，以策略命中/水下爆量为主；"
                 "水下票必须当日收盘前确认（涨停后追次日 T+5 -1.03%），技术补位仅观察。")
    if r.get("fake_note"):
        body += "\n\n【放量突破回避】" + r["fake_note"].strip()
    if r.get("chase_note"):
        body += "\n\n【放量追高回避】" + r["chase_note"].strip()
    if r.get("board_note"):
        body += "\n\n【板块权限过滤】" + r["board_note"].strip()
    if r.get("guishou_note"):
        body += "\n\n" + r["guishou_note"].strip()

    if buy_lines:
        body += "\n\n【ETF·可买入】" + "".join(f"\n{l}" for l in buy_lines)
    if dip_lines:
        body += "\n\n【ETF·抄底观察（分批，勿一次打满）】" + "".join(f"\n{l}" for l in dip_lines)
    if rev_lines:
        body += "\n\n【持仓 ETF 复核】" + "".join(f"\n{l}" for l in rev_lines)
    if near_lines:
        body += "\n\n【ETF·临界观察】" + "".join(f"\n{l}" for l in near_lines)
    if not (buy_lines or dip_lines or rev_lines or near_lines):
        body += "\n\n【ETF】池内暂无可买入/抄底建议。"
    if stocks:
        snap, _ = market_scan.current_scan(r['date'].replace('-', ''), market_scan.effective_config())
        ign = snap.get('ignition') or {}
        tier = {'probe': '试错档', 'full': '全仓档'}.get(ign.get('size_tier'), '档位未知')
        if snap['running'] or not snap['last_scan'] or snap['outcome'] not in ('complete', 'paused'):
            body += "\n\n【广度档位】暂无有效扫描"
        else:
            paused = '，策略暂停开新仓' if snap['outcome'] == 'paused' else ''
            body += f"\n\n【广度档位】{snap['last_scan'][11:19]} 全市场扫描 · {tier}{paused}"
    body += "\n\n尾盘买入≈收盘价成交；ETF 确认口径以 15:20 收盘复核为准；不构成投资建议。"

    try:
        notifications.add(title, body, [], kind="market")
        if cfg.notification:
            notifier.broadcast(cfg.notification, title, body, [])
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 推送失败: {exc}")

    # 落盘（原子写）
    try:
        import os
        out = {"date": r["date"], "label": label, "stocks": stocks, "etf": etf,
               "etf_pre": pre, "fake_note": r.get("fake_note", ""),
               "chase_note": r.get("chase_note", ""),
               "board_note": r.get("board_note", ""),
               "guishou_note": r.get("guishou_note", ""),
               "pushed_at": datetime.now().isoformat(timespec="seconds")}
        tmp = STATE_DIR / f"tailpick_{r['date']}.json.tmp"
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATE_DIR / f"tailpick_{r['date']}.json")
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 落盘失败: {exc}")

    # 明日候选 → 生成次日的低吸观察（区间=[昨收, +3%]，止损=信号日最低）
    if label == "明日候选" and stocks:
        try:
            n = persist_buy_watch(stocks)
            print(f"[tailpick] 低吸观察已登记 {n} 只（次日盘中生效）")
        except Exception as exc:  # noqa: BLE001
            print(f"[tailpick] 低吸观察登记失败: {exc}")

    return {"success": True, "date": r["date"], "label": label,
            "stocks": stocks, "etf": etf}


def latest(date: str | None = None) -> dict[str, Any] | None:
    """读取当日（或指定日）已推送的优选结果。"""
    if date is None:
        d = ds.effective_trading_date()["date"]
        date = d if "-" in d else f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    p = STATE_DIR / f"tailpick_{date}.json"
    if not p.exists():
        return None
    try:
        result = json.loads(p.read_text(encoding="utf-8"))
        sell_codes = _blocked_buy_codes(result.get("date") or date)
        result["stocks"] = [s for s in result.get("stocks", [])
                            if str(s.get("code", "")).zfill(6) not in sell_codes]
        _mark_box_top(result["stocks"], result.get("date") or date)
        return result
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 低吸提醒（2026-12-03）：候选确认时价格已涨过一波，实测次日早盘常高开
# 0.3~1.8% 并回踩——把「尾盘追认式提醒」前置为「次日盘中回落进区间即提醒」。
# ---------------------------------------------------------------------------

WATCH_FILE = STATE_DIR / "tailpick_watch.json"
_WATCH_LOCK = threading.RLock()


def _watch_day(value) -> str:
    return str(value).replace("-", "")[:8]


def build_buy_watch(stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从候选股生成低吸观察：区间=[昨收, 昨收×1.03]，止损=信号日最低。

    此处昨收指提醒生效日的昨收，即候选生成日的收盘价。

    区间口径：昨日候选收盘确认后，次日平开~高开 3% 以内的回踩都算低吸区
    （高开 >3% 说明情绪过热，不追、等更深回踩或放弃）；止损取信号日最低价
    ——收盘跌破即信号证伪。仅策略命中票（pool=strategy）参与；水下爆量票
    必须当日盘中埋伏（次日追高为负期望），技术补位票本身负期望均不设低吸。
    """
    items: list[dict[str, Any]] = []
    sig_day = ds.effective_trading_date()["date"]   # 候选生成日（=信号日）
    for s in stocks or []:
        if s.get("pool") != "strategy":
            continue
        code = str(s.get("code") or "")
        if not (len(code) == 6 and code.isdigit()):
            continue
        try:
            df = ds.stock_history(code, days=30)
        except Exception as exc:  # noqa: BLE001
            print(f"[tailpick] 低吸观察 K线失败 {code}: {str(exc)[:60]}")
            continue
        if df is None or len(df) < 6 or not {"date", "close", "low"} <= set(df.columns):
            continue
        day_rows = df.loc[df["date"].astype(str).map(_watch_day) == _watch_day(sig_day)]
        if day_rows.empty:
            continue
        signal_close = float(day_rows["close"].iloc[-1])
        sig_low = float(day_rows["low"].iloc[-1])
        zone_lo, zone_hi = round(signal_close, 2), round(signal_close * 1.03, 2)
        stop = round(sig_low, 2)
        if not (all(math.isfinite(v) for v in (zone_lo, zone_hi, stop))
                and 0 < stop <= zone_lo < zone_hi):
            continue
        items.append({"code": code, "name": s.get("name") or code,
                      "zone_lo": zone_lo, "zone_hi": zone_hi, "stop": stop,
                      "signal": s.get("signal"), "sig_day": sig_day})
    return items


def _load_watch() -> dict[str, Any] | None:
    try:
        return json.loads(WATCH_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _save_watch(state: dict[str, Any]) -> None:
    import os
    tmp = WATCH_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, WATCH_FILE)


def persist_buy_watch(stocks: list[dict[str, Any]]) -> int:
    """落盘低吸观察（原子写），返回条数。生成日不触发，次日首个交易会话激活。"""
    items = build_buy_watch(stocks)
    state = {"created": _watch_day(ds.effective_trading_date()["date"]), "items": items,
             "pushed_at": datetime.now().isoformat(timespec="seconds")}
    with _WATCH_LOCK:
        old = _load_watch() or {}
        if _watch_day(old.get("created")) == state["created"]:
            prior = {it["code"]: it for it in old.get("items", [])}
            for item in items:
                for key in ("events", "invalid"):
                    if key in prior.get(item["code"], {}):
                        item[key] = prior[item["code"]][key]
        _save_watch(state)
    return len(items)


def watch_check() -> dict[str, Any]:
    with _WATCH_LOCK:
        return _watch_check()


def _watch_check() -> dict[str, Any]:
    """盘中低吸提醒（调度每分钟调用）：候选回落进买入区间/跌破止损即提醒。

    激活条件：生成日次日（首个交易会话）生效一次；交易时段内每标的
    「进区间」与「破位」各至多提醒一次，重复调用不刷屏。
    """
    cfg = load_config()
    if not cfg.scan.tailpick_watch_enabled:
        return {"success": True, "alerts": [], "reason": "低吸提醒未启用"}
    eff = ds.effective_trading_date()
    state = _load_watch()
    if not state or not state.get("items"):
        return {"success": True, "alerts": [], "reason": "无低吸观察"}
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now.strftime("%Y%m%d")
    if eff["market_status"] != "trading" or _watch_day(eff["date"]) != today:
        return {"success": True, "alerts": [], "reason": "非交易时段"}
    if _watch_day(state.get("created")) == today:
        return {"success": True, "alerts": [], "reason": "生成日不触发（候选面向次日）"}
    previous = _watch_day(ds.previous_trading_date())
    if _watch_day(state.get("created")) != previous:
        return {"success": True, "alerts": [], "reason": "低吸名单过期，仅下一交易日有效"}
    if state.get("active_date") != today:
        state["active_date"] = today
        _save_watch(state)
    codes = [it["code"] for it in state["items"]]
    quotes = ds.spot_quote_map(codes) or {}
    alerts: list[dict[str, Any]] = []
    for it in state["items"]:
        q = quotes.get(it["code"]) or {}
        received = datetime.now(ZoneInfo("Asia/Shanghai"))
        try:
            quote_at = datetime.strptime(str(q.get("quote_time", "")), "%Y%m%d%H%M%S").replace(tzinfo=received.tzinfo)
            age = (received - quote_at).total_seconds()
        except ValueError:
            continue
        live = _f(q.get("price"))
        if not live or not math.isfinite(live) or live <= 0 or not 0 <= age <= 90 or quote_at.date() != received.date():
            continue
        if received.strftime("%Y%m%d") != today or not ("09:30" <= received.strftime("%H:%M") < "11:30"
                                                        or "13:00" <= received.strftime("%H:%M") < "15:00"):
            continue
        if not (0 < it["stop"] <= it["zone_lo"] < it["zone_hi"]):
            continue
        name = it["name"]
        events = it.setdefault("events", {})
        low = _f(q.get("low"))
        if live <= it["stop"] or (low and low > 0 and low <= it["stop"]):
            it["invalid"] = True
        kind = "stop" if it.get("invalid") else "in"
        # 主动止盈提示（2026-12-19）：候选票冲出低吸区上沿且较昨收涨幅达标时，
        # 不再静默跳过——提示"已冲高、勿追高"。参数复用 sell.spike（两处共用一套阈值）。
        # zone_lo=信号日收盘=昨收，涨幅用它作锚；stop 破位优先级最高，不覆盖。
        gap_pct = (live / it["zone_lo"] - 1) * 100 if it["zone_lo"] > 0 else 0.0
        spike_on = bool(getattr(cfg.sell, "spike_enabled", False)
                        and getattr(cfg.sell, "spike_zone_enabled", True))
        spike_pct = float(getattr(cfg.sell, "spike_zone_pct", 6.0))
        if kind != "stop" and spike_on and live > it["zone_hi"] and gap_pct >= spike_pct:
            kind = "spike"
        if kind == "in" and not it["zone_lo"] <= live <= it["zone_hi"]:
            continue
        if kind not in events:
            if kind == "stop":
                alert = {"code": it["code"], "name": name, "kind": "低吸·破位放弃",
                           "price": live, "zone": f"{it['zone_lo']}~{it['zone_hi']}",
                           "stop": it["stop"],
                           "note": f"日内已触及止损 {it['stop']}，候选失效；回升不重新激活，等待新信号"}
            elif kind == "spike":
                alert = {"code": it["code"], "name": name, "kind": "冲高·勿追高",
                           "price": live, "zone": f"{it['zone_lo']}~{it['zone_hi']}",
                           "stop": it["stop"],
                           "note": f"现价较昨收 +{gap_pct:.1f}%（≥{spike_pct:g}%）已冲出低吸区上沿；"
                                   "追高为负期望，不追。若已按快车道买入，可参照冲高兑现口径分批止盈"}
            else:
                alert = {"code": it["code"], "name": name, "kind": "低吸机会",
                           "price": live, "zone": f"{it['zone_lo']}~{it['zone_hi']}",
                           "stop": it["stop"],
                           "note": f"现价进入信号日收盘~+3%区间；止损{it['stop']}；区间≠确认，新买A股当日不可卖"}
            events[kind] = {"alert": alert, "delivered": []}
        event = events[kind]
        # 邮件失败重试时使用本次有效报价，避免把旧机会价当作现价。
        event["alert"]["price"] = live
        a = event["alert"]
        title = f"【低吸提醒】{received.strftime('%H:%M')} {name}·{a['kind']}"
        body = f"{name}({it['code']})【{a['kind']}】现价{live}｜低吸区{a['zone']}｜止损{a['stop']}｜{a['note']}"
        _save_watch(state)
        targets = [("site", None)] + [(f"email:{ch.id}", ch) for ch in cfg.notification if ch.enabled]
        sent = False
        for key, channel in targets:
            if key in event["delivered"]:
                continue
            delivery_time = datetime.now(received.tzinfo)
            if (delivery_time - quote_at).total_seconds() > 90:
                break
            if not ("09:30" <= delivery_time.strftime("%H:%M") < "11:30"
                    or "13:00" <= delivery_time.strftime("%H:%M") < "15:00"):
                break
            try:
                if channel is None:
                    notifications.add(title, body, [], kind="market")
                else:
                    result = notifier.broadcast([channel], title, body, [])
                    if not result or not all(r.get("success") for r in result):
                        continue
                event["delivered"].append(key)
                _save_watch(state)
                sent = True
            except Exception as exc:  # noqa: BLE001
                print(f"[tailpick] 低吸提醒推送失败: {exc}")
        if sent:
            alerts.append(dict(a))
    return {"success": True, "alerts": alerts, "checked": len(state["items"])}
