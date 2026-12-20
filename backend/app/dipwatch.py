"""水下低吸盘中提醒（2026-12-16，v2.0.29，提醒级）。

回测依据（STRATEGY_BOUNDARY 第二十九节，bt_underwater_1215.py）：
- 12-15 涨停票分时解剖（40 只）：76% 首封前盘中曾到水下；10:00 时点 28% 仍在
  水下/0~2%；10:00 可买 24/40 只、买点到收盘均值 +4.6%；10:00 前累计量中位 =
  昨日全天量 0.88 倍——早盘巨量是涨停票共同特征。
- 假阳性对照（12-15 全市场 5,222 只）：无条件水下买入 -0.41%/胜率 39%/涨停率 0.80%
  ——纯「水下」是负期望陷阱。
- 5 年 ≈320 万水下开盘样本消融：全天量/5日均量 ≥2.5 组当日 +3.65%/胜率 73%/
  涨停率 9.91%（缩量组 -0.12%/47%），单调关系完美；且「水下+爆量&当日涨停→次日追」
  T+5 -1.03%——埋伏必须当日盘中，不能涨停后追。

规则（用户 2026-12-16 决策：立即做成提醒级）：
- 白名单：近 10 个交易日涨停池并集 ∪ 断板观察名单 ∪ 持仓（贝岭 12-15 型
  「首板后横盘数日再点火」不在昨日涨停池，必须用 10 日并集覆盖）。
- 时段 9:35~14:30（尾盘由 tailpick 覆盖）。
- 现价较昨收 -2%~+1.5%（水下/0 轴）；
- 实时量比 ≥2.5（腾讯源口径；降级源无量比按 amount 进度折算，折算失败跳过）；
- 现价 ≥ 分时均价 VWAP（承接确认；VWAP 异常时跳过，拒绝坏数据）。
- 每票每日一次；邮件+站内【水下低吸】。提醒不等于成交，不自动下单。
"""
from __future__ import annotations

import json
import math
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from . import datasource as ds, duanbanwatch, notifications, notifier
from .config import load_config
from .scanstore import _atomic_write

DATA = Path(__file__).resolve().parents[1] / "data" / "dip_watch"
SH = ZoneInfo("Asia/Shanghai")
RULES = {"band_low": -0.02, "band_high": 0.015, "vr_min": 2.5,
         "pool_days": 10, "start": "09:35", "end": "14:55",
         "surge_after": "14:40", "surge_min": 0.02,   # R9：尾盘急拉捕捉（次日低吸衔接）；窗口延至14:55
         "min_amount_yi": 2.0}  # 流动性下限：预估全天成交额≥2亿（与 tailpick MIN_AMOUNT 统一）


_lock = threading.Lock()
_state: dict = {"date": "", "pool": [], "pool_built": "", "sent": set(), "events": []}


def _today() -> str:
    return ds.effective_trading_date()["date"]


def _load() -> dict:
    try:
        return json.loads((DATA / f"{_today()}.json").read_text())
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save(state: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload["sent"] = sorted(state["sent"])
    _atomic_write(DATA / f"{state['date']}.json", payload)


def _prev_trading_date(today: str) -> str | None:
    """今日前一交易日（YYYYMMDD）。"""
    try:
        dates = ds._trading_dates_back(2)
    except Exception:  # noqa: BLE001
        return None
    return dates[-2] if len(dates) >= 2 else None


def surge_file(date: str) -> Path:
    return DATA / f"surge_{date}.json"


def _save_surge(date: str, items: list[dict]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    _atomic_write(surge_file(date), {"date": date, "items": items})


def _prev_tail_surge_codes(today: str) -> list[str]:
    """昨日尾盘急拉名单（忠告 R9：尾盘急拉次日低开率 80.9%，低开=水下埋伏窗口）。"""
    prev = _prev_trading_date(today)
    if not prev:
        return []
    try:
        data = json.loads(surge_file(prev).read_text())
        return [str(x.get("code") or "").zfill(6) for x in data.get("items", [])
                if str(x.get("code") or "").zfill(6)]
    except (FileNotFoundError, ValueError, OSError):
        return []


def _recent_limitup_codes(today: str, days: int) -> list[str]:
    """近 N 个交易日的涨停池代码并集（每日构建一次缓存）。

    dates_back 返回含今日的升序日期（YYYYMMDD），取今日之前的 days 个交易日。
    """
    codes: set[str] = set()
    try:
        dates = ds._trading_dates_back(days + 1)
    except Exception:  # noqa: BLE001
        dates = []
    prev_dates = dates[:-1][-days:] if len(dates) >= 2 else []
    for d in prev_dates:
        try:
            pool = ds.limit_up_pool_detail(d, ttl=600)
        except Exception:  # noqa: BLE001
            continue
        for r in pool or []:
            c = str(r.get("code") or "").zfill(6)
            if c:
                codes.add(c)
    return sorted(codes)


def build_pool() -> dict[str, list[str]]:
    """白名单 = 近10日涨停并集 ∪ 断板观察 ∪ 持仓。开盘后首次 poll 构建。"""
    today = _today()
    cfg = load_config()
    if _state.get("pool_built") == today and _state.get("pool"):
        return {"codes": _state["pool"], "sources": _state.get("sources", {})}
    codes: set[str] = set()
    sources: dict[str, list[str]] = {}
    lu = _recent_limitup_codes(today, RULES["pool_days"])
    if lu:
        codes.update(lu)
        sources["近10日涨停"] = lu
    try:
        ts = _prev_tail_surge_codes(today)
        ts = [c for c in ts if c]  # 已 zfill
        if ts:
            codes.update(ts)
            sources["昨日尾盘急拉"] = ts
    except Exception:  # noqa: BLE001
        pass
    try:
        watch = duanbanwatch._load() or {}
        db = [str(x.get("code") or "").zfill(6) for x in watch.get("items", [])]
        db = [c for c in db if len(c) == 6]
        if db:
            codes.update(db)
            sources["断板观察"] = db
    except Exception:  # noqa: BLE001
        pass
    holds = [c for c in cfg.holdings if len(str(c)) >= 6]
    if holds:
        codes.update(holds)
        sources["持仓"] = holds
    with _lock:
        _state["date"] = today
        _state["pool"] = sorted(codes)
        _state["sources"] = sources
        _state["pool_built"] = today
        saved = _load()
        _state["sent"] = set(saved.get("sent", []))
    return {"codes": sorted(codes), "sources": sources}


def _session_frac() -> float | None:
    """当前时点已完成的交易分钟占全天 240 分钟的比例（含 5 分钟最小保护）。"""
    now = datetime.now(SH)
    t = now.hour * 60 + now.minute
    if t >= 13 * 60:
        mins = 120 + (t - 13 * 60)
    elif t >= 9 * 60 + 30:
        mins = t - 9 * 60 - 30
    else:
        return None
    if mins <= 5:
        return None
    return max(0.05, min(1.0, mins / 240))


def _vr_estimate(q: dict) -> float | None:
    """降级源无量比时按 amount 进度折算（当日折算全天 / 昨日全天）。失败返回 None。"""
    amount = q.get("amount")
    pre_close = q.get("pre_close")
    if not amount or not pre_close:
        return None
    frac = _session_frac()
    if frac is None:
        return None
    try:
        hist = ds.stock_history(str(q["code"]), days=10)
        if hist is None or len(hist) < 2:
            return None
        prev_amount = float(hist["amount"].astype(float).iloc[-1])
        if prev_amount <= 0:
            return None
        return float(amount) / frac / prev_amount
    except Exception:  # noqa: BLE001
        return None


def _check(code: str, q: dict, enforce_liquidity: bool = True) -> dict | None:
    """水下低吸判定。

    enforce_liquidity=True（dipwatch 盘中）：按时段进度折算预估全天成交额，<2亿拒绝。
    enforce_liquidity=False（tailpick 尾盘调用）：amount 已是接近全天的快照额，
    tailpick 自身有 MIN_AMOUNT 预筛，不再折算，避免尾盘/非交易时段误杀。
    """
    price = q.get("price")
    pre = q.get("pre_close")
    if not price or not pre or pre <= 0:
        return None
    gain = price / pre - 1
    if not (RULES["band_low"] <= gain <= RULES["band_high"]):
        return None
    vr = q.get("volume_ratio")
    if vr is None:
        vr = _vr_estimate(q)
    if vr is None or vr < RULES["vr_min"]:
        return None
    vol = q.get("volume")
    amount = q.get("amount")
    # 流动性下限：量比是相对昨日同期，地量股昨日几无成交时今日稍放即达标，
    # 但绝对成交额极小（用户反馈「底下没多少成交量也报送」→ 买不进/易操纵）。
    est_full_yi = None
    if enforce_liquidity:
        # 按当前时段进度折算全天成交额，<2 亿直接跳过（早盘小量不误伤）。
        frac = _session_frac()
        if not amount or frac is None:
            return None
        est_full_yi = float(amount) / frac / 1e8
        if est_full_yi < RULES["min_amount_yi"]:
            return None
    vwap = None
    if vol and amount and vol > 0:
        vwap = float(amount) / (float(vol) * 100)   # 腾讯量=手、额=元
        lo, hi = float(q.get("low") or 0), float(q.get("high") or 0)
        if not (hi * 0.98 <= vwap <= hi * 1.02 and lo <= vwap <= hi):
            vwap = None                              # 坏数据拒绝
    if vwap is None or price < vwap:                 # 承接确认：现价须站上分时均价
        return None
    return {
        "code": code, "name": q.get("name") or code,
        "price": round(float(price), 2), "pre_close": round(float(pre), 2),
        "gain": round(gain * 100, 2), "volume_ratio": round(float(vr), 2),
        "vwap": round(vwap, 3), "turnover": q.get("turnover"),
        "est_amount_yi": round(est_full_yi, 2) if est_full_yi is not None else None,
        "quote_time": q.get("quote_time") or "",
    }


def poll() -> dict:
    today = _today()
    status = ds.market_status()
    if status["status"] != "trading":
        return {"success": True, "reason": "非交易时段", "alerts": []}
    hm = status["time"][:5]
    if not (RULES["start"] <= hm <= RULES["end"]):
        return {"success": True, "reason": f"时段外({hm})", "alerts": []}
    with _lock:
        if _state.get("date") != today:
            _state.update({"date": today, "pool": [], "pool_built": "", "sent": set(), "events": [],
                           "snap_1430": None, "surge_saved": "", "surge_count": 0})
        sent = set(_state.get("sent", set()))
    pool = build_pool()
    codes = pool["codes"]
    if not codes:
        return {"success": True, "reason": "白名单为空", "alerts": []}
    quotes = ds.spot_quote_map(codes, ttl=30)
    alerts = []
    for code, q in quotes.items():
        if code in sent or not q.get("price"):
            continue
        q["code"] = code
        try:
            hit = _check(code, q)
        except Exception:  # noqa: BLE001
            continue
        if hit:
            hit["background"] = "、".join(f"{k}({len(v)})" for k, v in pool["sources"].items() if code in set(v)) or "白名单"
            alerts.append(hit)
    if alerts:
        _notify(alerts)
        with _lock:
            _state["sent"] = _state.get("sent", set()) | {a["code"] for a in alerts}
            _state["events"] = (_state.get("events", []) + alerts)[-200:]
            _save({"date": today, "sent": sorted(_state["sent"]), "events": _state["events"]})

    # 尾盘急拉捕捉（忠告 R9：尾盘30分钟涨2%+ → 次日低开率 80.9%）。
    # 14:30~14:35 记录白名单价格快照；≥14:40 对比现价，涨幅≥2% 落盘 surge_YYYYMMDD.json，
    # 次日 build_pool 并入「昨日尾盘急拉」来源，衔接水下低吸窗口。
    if hm >= "14:30" and not _state.get("snap_1430"):
        with _lock:
            _state["snap_1430"] = {c: float(q["price"]) for c, q in quotes.items()
                                   if q.get("price") and np.isfinite(float(q["price"]))}
    if hm >= RULES["surge_after"] and _state.get("snap_1430") and _state.get("surge_saved") != today:
        surges = []
        for c, q in quotes.items():
            base = _state["snap_1430"].get(c)
            if base and q.get("price"):
                try:
                    g = float(q["price"]) / base - 1
                except (TypeError, ZeroDivisionError):
                    continue
                if np.isfinite(g) and g >= RULES["surge_min"]:
                    surges.append({"code": c, "name": q.get("name") or c,
                                   "surge_pct": round(g * 100, 2), "price": q.get("price")})
        if surges:
            try:
                _save_surge(today, surges)
                with _lock:
                    _state["surge_saved"] = today
                    _state["surge_count"] = len(surges)
            except Exception:  # noqa: BLE001
                pass
    return {"success": True, "alerts": alerts, "pool": len(codes), "sent_count": len(sent)}


def _notify(alerts: list[dict]) -> None:
    names = "、".join(f"{a['name']}({a['code']})" for a in alerts[:10])
    title = f"【水下低吸·提醒】{len(alerts)} 只：{names}"
    body = "\n".join(
        f"{a['name']}({a['code']})｜白名单:{a['background']}"
        f"\n  现价 {a['price']}（昨收 {a['pre_close']}，{a['gain']:+.2f}%）｜量比 {a['volume_ratio']}｜"
        f"预估全天成交 {a.get('est_amount_yi', '--')}亿｜"
        f"分时均价 {a['vwap']}｜换手 {a['turnover'] or '--'}%｜{a['quote_time']}"
        f"\n  依据：水下+爆量(≥2.5×)当日 +3.65%/胜率73%（5年320万样本）；纯水下 -0.41% 负期望，量能是分水岭"
        for a in alerts[:10])
    body += "\n提醒≠成交，不自动下单；跌破分时均价线即失效，T+1 不可当日卖。"
    try:
        notifications.add(title, body, [], kind="market")
    except Exception:  # noqa: BLE001
        pass
    cfg = load_config()
    for channel in cfg.notification:
        if not channel.enabled:
            continue
        try:
            notifier.broadcast([channel], title, body, [])
        except Exception:  # noqa: BLE001
            continue


def status() -> dict:
    with _lock:
        return {"date": _state.get("date"), "pool_size": len(_state.get("pool") or []),
                "pool_built": _state.get("pool_built"),
                "sources": {k: len(v) for k, v in (_state.get("sources") or {}).items()},
                "sent": sorted(_state.get("sent") or []),
                "surge_saved": _state.get("surge_saved"),
                "surge_count": _state.get("surge_count", 0),
                "rules": RULES}
