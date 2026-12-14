"""断板弱转强（2026-12-10，v2.0.18）：连板≥2 断板票 · 次日竞价高开分层提醒。

回测依据（backtests/bt_duanban_fanbao.py，5 年 5,207 只，55,587 断板事件）：
- **断板日尾盘买入被证伪**：连板≥2 断板日收盘买入 T+1 出场 -1.41%/胜率 38.2%，
  连板越高越差（4板+ -2.28%）；「放量」无增益（巨量 9.9% 上板率反而低于
  温和放量 11.1%），仅「缩量=买盘枯竭」方向成立（-2.63%）；分年全负。
- **次日竞价弱转强是唯一正期望入口**（用户"断板当天没进场，第二天竞价弱转强"）：
  - 高开 ≥5%：上板率 77.0%/胜率 79.3%（n=222）——秒板档，竞价按开盘价可成交；
  - 高开 2~5%：上板率 33.8%/出场均 +1.23%/胜率 50.1%（n=639）——主档，
    2021~2026 六个年份 5 正 1 平（2024 -0.26%）；
  - 平开 0~2%：+0.69%/48.9%——观察档；
  - 低开：不提醒（正均值来自低开触板的数学放大，中位 0，非用户口径）。
- 断板日收盘位置/量能对次日竞价分层的期望**无区分度**（各桶 +0.88~+1.39 均匀），
  故不做断板日过滤，只登记名单供次日竞价判定。

数据流：盘后 15:30 用昨日涨停池（东财，streak=连板数）∩ 今日未封板 → 落盘
data/duanban_watch.json（原子写）；次日 9:27 取竞价快照算高开幅度 → 分层提醒。
每票每日至多一次；开关 scan.duanban_watch_enabled。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from . import datasource as ds, notifications, notifier
from .config import load_config

STATE_DIR = ds.DATA_DIR if hasattr(ds, "DATA_DIR") else None
if STATE_DIR is None:  # 兜底：与 tailpick 同目录
    from pathlib import Path
    STATE_DIR = Path(__file__).resolve().parents[1] / "data"
WATCH_FILE = STATE_DIR / "duanban_watch.json"

MIN_AMOUNT = 2e8
_GAP_BUCKETS = (
    (5.0, 1e9, "弱转强·秒板档", "上板率77%/胜率79%（5年222例）；竞价按开盘价可成交，"
                              "上板即按纪律处置，未上板当日了结"),
    (2.0, 5.0, "弱转强·主档", "上板率33.8%/出场均+1.23%/胜率50%（5年639例，6年份5正1平）；"
                              "板上确认持股、不板收盘前了结"),
    (0.0, 2.0, "弱转强·观察", "平开档期望+0.69%偏薄，仅观察开盘承接，不竞价追"),
)
_alerted: set[str] = set()
_alert_date: str | None = None


def _load() -> dict[str, Any] | None:
    try:
        return json.loads(WATCH_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _save(state: dict[str, Any]) -> None:
    import os
    tmp = WATCH_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, WATCH_FILE)


def _cb_label(pct: float, code: str) -> str:
    """断板日收盘位置（展示用，回测显示该维度对次日竞价无区分度）。"""
    thr = 19.7 if str(code).startswith(("300", "301", "688", "689")) else 9.7
    if pct <= -thr:
        return "跌停"
    for lo, hi, lab in ((-9.5, -5, "-9.5~-5"), (-5, -2, "-5~-2"), (-2, 0, "-2~0"),
                        (0, 2, "0~+2"), (2, 5, "+2~+5"), (5, 9.5, "+5~+9.5")):
        if lo <= pct < hi:
            return lab
    return "+5~+9.5"


def refresh() -> dict[str, Any]:
    """盘后（15:30）登记今日断板票：昨日涨停池连板≥2 ∩ 今日未封板。"""
    eff = str(ds.effective_trading_date()["date"])
    today = eff if "-" in eff else f"{eff[:4]}-{eff[4:6]}-{eff[6:8]}"
    prev_raw = str(ds.previous_trading_date())
    prev = prev_raw if "-" in prev_raw else f"{prev_raw[:4]}-{prev_raw[4:6]}-{prev_raw[6:8]}"
    try:
        pool = ds.limit_up_pool_detail(prev) or []
    except Exception as exc:  # noqa: BLE001
        print(f"[duanban] 涨停池失败: {str(exc)[:80]}")
        return {"success": False, "reason": "涨停池不可用"}
    cand = {d["code"]: d for d in pool if int(d.get("streak") or 1) >= 2}
    if not cand:
        state = {"date": today, "prev_pool": prev, "items": [],
                 "updated_at": datetime.now().isoformat(timespec="seconds")}
        _save(state)
        return {"success": True, "date": today, "kept": 0, "total": 0, "note": "昨日无连板≥2涨停"}
    codes = list(cand)
    quotes = ds.fresh_quote_map(codes, today)
    if not quotes:
        return {"success": False, "reason": "缺少有效收盘行情"}
    from . import tailpick as _tp
    items: list[dict[str, Any]] = []
    for code in codes:
        q = quotes.get(code) or {}
        name = str(q.get("name") or cand[code].get("name") or code)
        if "ST" in name.upper() or "退" in name or code.startswith(("4", "8", "92")):
            continue
        price = q.get("price")
        pct = q.get("change_pct")
        amt = q.get("amount") or 0
        try:
            price = float(price)
            pct = float(pct)
            amt = float(amt)
        except (TypeError, ValueError):
            continue
        if price <= 0 or amt < MIN_AMOUNT:
            continue
        if _tp._sealed(q, code):
            continue                      # 今日继续封板=未断板
        vr = None
        try:
            df = ds.stock_history(code, days=10)
            if df is not None and len(df) >= 6 and "volume" in df.columns:
                vols = df["volume"].astype(float).tolist()
                prev5 = vols[-6:-1]
                base = sum(prev5) / 5.0 if prev5 else 0.0
                if base > 0 and len(vols) >= 1:
                    vr = round(float(vols[-1]) / base, 2)
        except Exception:  # noqa: BLE001
            vr = None
        items.append({
            "code": code, "name": name,
            "streak": int(cand[code].get("streak") or 1),
            "close_pct": round(pct, 2), "close_bucket": _cb_label(pct, code),
            "amount_yi": round(amt / 1e8, 2), "vr": vr,
            "close_price": price,
        })
    state = {"date": today, "prev_pool": prev, "items": items,
             "updated_at": datetime.now().isoformat(timespec="seconds")}
    _save(state)
    return {"success": True, "date": today, "kept": len(items),
            "total": len(codes), "prev_pool": prev}


def auction_check(push: bool = True) -> dict[str, Any]:
    """次日 9:27 竞价分层：高开幅度 → 秒板档/主档/观察；低开不提醒。"""
    global _alert_date, _alerted
    eff = ds.effective_trading_date()
    today_raw = eff["session_date"]
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    state = _load()
    if not state or not state.get("items"):
        return {"success": True, "alerts": [], "reason": "无断板观察"}
    if state.get("date") == today:
        return {"success": True, "alerts": [], "reason": "生成日不触发"}
    prev = ds.previous_trading_date()
    prev = prev if "-" in prev else f"{prev[:4]}-{prev[4:6]}-{prev[6:8]}"
    if state.get("date") != prev:
        return {"success": True, "alerts": [], "reason": "观察名单过期"}
    if _alert_date != today:
        _alert_date, _alerted = today, set()

    cfg = load_config()
    codes = [it["code"] for it in state["items"]]
    quotes = ds.fresh_quote_map(codes, today, auction=True)
    alerts: list[dict[str, Any]] = []
    for it in state["items"]:
        q = quotes.get(it["code"]) or {}
        try:
            price = float(q.get("price"))
            pre = float(q.get("pre_close")) if q.get("pre_close") else None
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        gap = (price / pre - 1) * 100 if pre else q.get("change_pct")
        try:
            gap = float(gap)
        except (TypeError, ValueError):
            continue
        if gap < 0:
            continue                      # 低开不属于竞价弱转强口径
        kind, note = next(((k, n) for lo, hi, k, n in _GAP_BUCKETS if lo <= gap < hi),
                          (None, None))
        if kind is None:
            continue
        rec = {"code": it["code"], "name": it["name"], "kind": kind,
               "gap": round(gap, 2), "price": price, "streak": it.get("streak"),
               "close_bucket": it.get("close_bucket"), "note": note,
               "dedup": f"{it['code']}:{kind}"}
        if rec["dedup"] in _alerted:
            continue
        _alerted.add(rec["dedup"])
        alerts.append(rec)
    if alerts and push and getattr(cfg.scan, "duanban_watch_enabled", True):
        n_main = sum(1 for a in alerts if a["kind"] == "弱转强·主档")
        n_sec = sum(1 for a in alerts if a["kind"] == "弱转强·秒板档")
        title = (f"【断板弱转强 {datetime.now().strftime('%H:%M')}】"
                 f"主档{n_main} 秒板档{n_sec} 观察{len(alerts) - n_main - n_sec}"
                 "（高开≠确认，板上确认再执行）")
        body = ""
        for a in alerts:
            body += (f"\n- {a['name']}({a['code']})【{a['kind']}】竞价 {a['price']}"
                     f"（高开 {a['gap']:+.1f}%）｜{a['streak']}连板{'跌停' if a['close_bucket'] == '跌停' else ''}断板"
                     f"｜{a['note']}")
        body += ("\n\n回测口径：连板≥2断板票次日竞价高开分层；秒板档=高开≥5（上板率77%），"
                 "主档=高开2~5（上板率34%）；低开不在弱转强口径。"
                 "出场纪律：上板按板处置、未上板收盘前了结；不构成投资建议。")
        try:
            notifications.add(title, body, [], kind="market")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, [])
        except Exception as exc:  # noqa: BLE001
            print(f"[duanban] 弱转强推送失败: {exc}")
    return {"success": True, "date": today, "alerts": alerts,
            "checked": len(state["items"])}


def latest() -> dict[str, Any] | None:
    return _load()
