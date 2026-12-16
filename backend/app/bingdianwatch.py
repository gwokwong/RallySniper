"""冰点雷达（2026-12-16，v2.0.34）：冰点日盘中预估 + 抄底候选选票邮件。

检查结论（用户 2026-12-16 要求核查）：
- 系统原本唯一会在个股层面宣布「冰点期」的是 15:18 情绪面板（sentimentwatch），
  但 2026-12-03 之后一次都没送达过（build_panel 依赖收盘日线刷新完成，
  未就绪即返回 error，调度任务当天不重试）——历史冰点日（mom5≤-5，
  最近一波 11-17~11-26，最低 11-20 -12.19）没有收到过任何冰点邮件。
- ETF 层有 14:40 盘中冰点快报，但语义是「勿抄底」且是 ETF 池，不是个股选票。

回测边界（STRATEGY_BOUNDARY 第 111 行）：情绪冰点**整体**作买入信号已证伪
（13443 样本四种定义 T+10 全部转负 -0.4~-0.6%）——冰点日不做全市场接刀，
只推结构化候选。已验证的正期望线索：
- A 水下+爆量(≥2.5×)+VWAP承接：当日 +3.65%/胜率 73%（5年320万样本，dipwatch）
- B 冰点日首板：高低切窗口三线索（冰点背景 mom5≤-5 ∧ 高度断层，首板晋级
  确认后接力）——**观察级**，未独立验证阈值
- C 鬼手抄底当日信号：盘后 71.8%/+5.82%（tdxwatch 已验证）

盘中预估口径（无未来函数）：
  mom5_est(今日) = mom5_conf(昨日) + (今日等权抽样涨幅 - 滚出日等权涨幅) / 5
  今日等权涨幅用分层抽样（60/00/30/68 各~150 只）实时报价近似，
  抽样均值标准误 ≈0.12%，远小于阈值判定所需精度。收盘复核为准。

邮件：预估动量触及阈值当日一封「冰点雷达·抄底候选」（合并三类，防重每日一次）；
14:35 尾盘任务再发一封「冰点雷达·尾盘抄底」终版名单+执行口径（独立防重，用户
2026-12-16 要求尾盘通知执行抄底）；盘后情绪面板确认冰点期再补一封「冰点日确认」
（次日低吸口径）。提醒≠成交，不自动下单。
"""
from __future__ import annotations

import json
import threading
import time as _time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import datasource as ds, notifications, notifier, replay, tdxwatch
from .config import load_config

DATA = Path(__file__).resolve().parents[1] / "data" / "bingdian_watch"
SH = ZoneInfo("Asia/Shanghai")
RULES = {
    "start": "09:35", "end": "14:55",     # 盘中雷达时窗（与 dipwatch 一致）
    "tail_start": "14:30",                # 尾盘任务最早执行时刻（调度 14:35）
    "eq_sample_per_group": 150,           # 分层抽样每组只数（60/00/30/68/其他）
    "eq_cache_seconds": 300,              # 等权抽样缓存（避免频繁打行情源）
    "max_list": 10,                       # 每类候选邮件最多展示条数
}

_lock = threading.Lock()
_state: dict = {"date": "", "sent": False, "tail_sent": False, "est": None,
                "candidates": None, "confirmed": False, "events": []}
_eq_cache: dict = {"at": 0.0, "value": None}


def _today() -> str:
    return ds.effective_trading_date()["date"]


def _load() -> dict:
    try:
        return json.loads((DATA / f"{_today()}.json").read_text())
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    from .scanstore import _atomic_write
    payload = {k: _state.get(k) for k in ("date", "sent", "tail_sent", "est",
                                          "candidates", "confirmed")}
    payload["events"] = (_state.get("events") or [])[-50:]
    _atomic_write(DATA / f"{payload['date']}.json", payload)


def _ensure_state() -> None:
    today = _today()
    with _lock:
        if _state.get("date") != today:
            saved = _load()
            _state.update({"date": today, "sent": bool(saved.get("sent")),
                           "tail_sent": bool(saved.get("tail_sent")),
                           "est": saved.get("est"), "candidates": saved.get("candidates"),
                           "confirmed": bool(saved.get("confirmed")),
                           "events": saved.get("events") or []})


# ----------------------------- 盘中 mom5 预估 -----------------------------

def daily_eq_returns() -> dict[str, float]:
    """全市场逐日等权涨跌幅（与 replay.market_momentum 同口径：剔除北交所）。"""
    bars = replay._load_bars()
    acc: dict[str, list[float]] = {}
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")):
            continue
        p = df["pct_change"].to_numpy(dtype=float)
        d = [str(x)[:10] for x in df["date"]]
        for i, day in enumerate(d):
            v = p[i]
            if v == v:
                acc.setdefault(day, []).append(float(v))
    return {day: sum(vs) / len(vs) for day, vs in acc.items() if vs}


def _confirmed_mom5_map() -> dict[str, float]:
    out = {}
    for d, v in (replay.market_momentum(5) or {}).items():
        try:
            out[str(d)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def today_eq_return(sample: int | None = None) -> float | None:
    """今日等权涨幅近似：分层抽样实时报价均值（缓存 RULES['eq_cache_seconds']）。"""
    n = int(sample or RULES["eq_sample_per_group"])
    now = _time.time()
    with _lock:
        if _eq_cache["value"] is not None and now - _eq_cache["at"] < RULES["eq_cache_seconds"]:
            return _eq_cache["value"]
    bars = replay._load_bars()
    groups: dict[str, list[str]] = {"60": [], "00": [], "30": [], "68": [], "other": []}
    for code in bars:
        if code.startswith(("4", "8", "92")):
            continue
        g = code[:2] if code[:2] in ("60", "00", "30", "68") else "other"
        groups[g].append(code)
    picks: list[str] = []
    for g, codes in groups.items():
        step = max(1, len(codes) // n) if codes else 1
        picks.extend(codes[::step][:n])
    if not picks:
        return None
    try:
        quotes = ds.spot_quote_map(picks, ttl=60)
    except Exception:  # noqa: BLE001
        return None
    vals = []
    for q in quotes.values():
        chg = q.get("change_pct")
        if chg is None:
            chg = (float(q["price"]) / float(q["pre_close"]) - 1) * 100 \
                if q.get("price") and q.get("pre_close") else None
        if chg is not None and chg == chg:
            vals.append(float(chg))
    if len(vals) < 50:      # 抽样覆盖不足时宁可不估，拒绝坏数据
        return None
    est = sum(vals) / len(vals)
    with _lock:
        _eq_cache.update({"at": now, "value": est})
    return est


def estimate_mom5() -> dict | None:
    """盘中预估今日 mom5。数据不足（停牌日/缓存未就绪）返回 None，绝不硬猜。"""
    today = _today()
    bars_end = (replay.cache_status().get("end_date") or "").replace("-", "")
    if bars_end and bars_end >= today:      # 收盘数据已含今日 → 直接用确认值
        m = _confirmed_mom5_map().get(f"{today[:4]}-{today[4:6]}-{today[6:]}")
        if m is not None:
            return {"date": today, "est": m, "confirmed": True,
                    "mom5_yest": m, "rolling_out": None, "today_eq": None}
    mom = _confirmed_mom5_map()
    yest_key = f"{bars_end[:4]}-{bars_end[4:6]}-{bars_end[6:]}" if bars_end else None
    mom5_yest = mom.get(yest_key) if yest_key else None
    if mom5_yest is None:
        return None
    try:
        dates = ds._trading_dates_back(6)   # 升序含今日：dates[0]=今日-5（滚出日）
    except Exception:  # noqa: BLE001
        return None
    if len(dates) < 6:
        return None
    roll = dates[0]
    roll_key = f"{roll[:4]}-{roll[4:6]}-{roll[6:]}"
    ret_roll = daily_eq_returns().get(roll_key)
    if ret_roll is None:
        return None
    today_eq = today_eq_return()
    if today_eq is None:
        return None
    est = mom5_yest + (today_eq - ret_roll) / 5.0
    return {"date": today, "est": round(est, 2), "confirmed": False,
            "mom5_yest": round(mom5_yest, 2), "rolling_out": roll_key,
            "ret_rolling_out": round(ret_roll, 2), "today_eq": round(today_eq, 2)}


# ----------------------------- 抄底候选（三类） -----------------------------

def _dip_file(today: str) -> Path:
    """dipwatch 当日落盘文件（独立函数便于测试替换）。"""
    return (Path(__file__).resolve().parents[1] / "data" / "dip_watch"
            / f"{today[:4]}-{today[4:6]}-{today[6:]}.json")


def _dip_events(today: str) -> list[dict]:
    """dipwatch 当日已触发的水下+爆量+VWAP 承接事件（直接读落盘，不重复判定）。"""
    try:
        data = json.loads(_dip_file(today).read_text())
    except (FileNotFoundError, ValueError, OSError):
        return []
    out, seen = [], set()
    for e in data.get("events") or []:
        c = str(e.get("code") or "").zfill(6)
        if c and c not in seen:
            seen.add(c)
            out.append({"code": c, "name": e.get("name") or c,
                        "gain": e.get("gain"), "volume_ratio": e.get("volume_ratio")})
    return out


def _first_boards(today: str) -> list[dict]:
    """冰点日首板：当日涨停池连板数=1（观察级，高低切窗口三线索）。"""
    try:
        pool = ds.limit_up_pool_detail(today, ttl=600) or []
    except Exception:  # noqa: BLE001
        return []
    rows = [r for r in pool if int(r.get("streak") or 0) == 1]
    rows.sort(key=lambda r: float(r.get("seal_fund") or 0), reverse=True)
    return [{"code": r["code"], "name": r.get("name") or r["code"],
             "first_seal": r.get("first_seal"), "seal_fund": r.get("seal_fund")}
            for r in rows[:RULES["max_list"]]]


def _guishou_today() -> list[dict]:
    """鬼手抄底当日信号（days_ago=0；后台计算未就绪时返回空并标注）。"""
    try:
        r = tdxwatch.latest_signals(3, block=False)
    except Exception:  # noqa: BLE001
        return []
    if r.get("computing"):
        return []
    out = []
    for code, sigs in (r.get("signals") or {}).items():
        c = str(code).zfill(6)
        for s in sigs or []:
            days_ago = s.get("days_ago")
            days_ago = int(days_ago) if days_ago is not None else 99
            if s.get("signal") == "鬼手抄底" and days_ago == 0:
                out.append({"code": c})
                break
    return out


def collect_candidates(today: str | None = None) -> dict:
    today = today or _today()
    return {"dip": _dip_events(today), "first_board": _first_boards(today),
            "guishou": _guishou_today()}


# ----------------------------- 邮件 -----------------------------

def _fmt_candidates(c: dict) -> str:
    lines = []
    if c["dip"]:
        rows = "、".join(f"{x['name']}({x['code']}) {x['gain']:+.1f}%×量比{x['volume_ratio']}"
                         for x in c["dip"][:RULES["max_list"]] if x.get("gain") is not None) \
            or "、".join(f"{x['name']}({x['code']})" for x in c["dip"][:RULES["max_list"]])
        lines.append(f"A·水下+爆量承接({len(c['dip'])})：{rows}\n   依据：+3.65%/胜率73%（5年320万样本）")
    if c["first_board"]:
        rows = "、".join(f"{x['name']}({x['code']}) {x.get('first_seal') or ''}封"
                         for x in c["first_board"][:RULES["max_list"]])
        lines.append(f"B·冰点日首板({len(c['first_board'])})：{rows}\n   依据：冰点背景首板晋级接力（观察级，未独立验证）")
    if c["guishou"]:
        rows = "、".join(f"{x['code']}" for x in c["guishou"][:RULES["max_list"]])
        lines.append(f"C·鬼手抄底({len(c['guishou'])})：{rows}\n   依据：盘后 71.8%/+5.82%（已验证）")
    if not lines:
        lines.append("今日无符合结构化条件的候选（宁可错过，不做全市场接刀）。")
    return "\n".join(lines)


RISK_NOTE = (
    "\n\n⚠️ 冰点≠买点：情绪冰点整体作买入信号已证伪（四种定义 T+10 全部 -0.4~-0.6%）——"
    "只做上面结构化候选，分批建仓/等企稳确认，跌破分时均价线即失效。\n"
    "提醒≠成交，不自动下单；预估动量以收盘复核为准。")


def _broadcast(title: str, body: str) -> None:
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


def poll() -> dict:
    """盘中雷达（每10分钟调度）：预估动量触冰点阈值 → 合并候选邮件，每日一封。"""
    _ensure_state()
    today = _today()
    status = ds.market_status()
    if status["status"] != "trading":
        return {"success": True, "reason": "非交易时段"}
    hm = status["time"][:5]
    if not (RULES["start"] <= hm <= RULES["end"]):
        return {"success": True, "reason": f"时段外({hm})"}
    if _state.get("sent"):
        return {"success": True, "reason": "今日已推送", "est": _state.get("est")}
    est = estimate_mom5()
    if est is None:
        return {"success": True, "reason": "预估数据不足，跳过"}
    th = float(load_config().market_regime.momentum_dead_low)
    if est["est"] > th:
        return {"success": True, "reason": f"预估 {est['est']:.2f}% 未触冰点(≤{th:g}%)", "est": est["est"]}
    cand = collect_candidates(today)
    title = (f"【冰点雷达·抄底候选】{today} 预估5日动量 {est['est']:+.2f}% ≤ {th:g}%"
             f"{'（已收盘确认）' if est.get('confirmed') else '（盘中预估·收盘复核为准）'}")
    body = "判定：\n"
    if est.get("confirmed"):
        body += f"- 收盘确认 mom5={est['est']:+.2f}%（K线缓存已含今日）"
    else:
        body += (f"- 昨日确认 mom5={est['mom5_yest']:+.2f}%｜今日等权抽样 {est['today_eq']:+.2f}%"
                 f"｜滚出日({est['rolling_out']}) {est['ret_rolling_out']:+.2f}%"
                 f" → 预估 {est['est']:+.2f}%")
    body += "\n\n抄底候选（只做结构化，不接刀全市场）：\n" + _fmt_candidates(cand) + RISK_NOTE
    _broadcast(title, body)
    with _lock:
        _state.update({"sent": True, "est": est["est"], "candidates": cand})
        _state["events"] = (_state.get("events") or []) + [{
            "time": datetime.now(SH).isoformat(timespec="seconds"),
            "est": est["est"], "dip": len(cand["dip"]),
            "first_board": len(cand["first_board"]), "guishou": len(cand["guishou"])}]
        _save()
    return {"success": True, "est": est["est"], "candidates": cand}


def tail_check() -> dict:
    """尾盘抄底通知（14:35 调度，v2.0.35）：冰点日尾盘终版候选 + 执行口径。

    独立于盘中 poll() 的每日防重（tail_sent 单独计数）——盘中已发过仍会发，
    因为盘中邮件是「预警」，尾盘邮件是「可执行的终版名单」（用户 2026-12-16
    明确要求：冰点日尾盘通知，尾盘抄底）。
    """
    _ensure_state()
    today = _today()
    status = ds.market_status()
    if status["status"] != "trading":
        return {"success": True, "reason": "非交易时段"}
    hm = status["time"][:5]
    if hm < RULES["tail_start"]:
        return {"success": True, "reason": f"未到尾盘({hm})"}
    if _state.get("tail_sent"):
        return {"success": True, "reason": "尾盘已推送"}
    est = estimate_mom5()
    if est is None:
        return {"success": True, "reason": "预估数据不足，跳过"}
    th = float(load_config().market_regime.momentum_dead_low)
    if est["est"] > th:
        return {"success": True, "reason": f"预估 {est['est']:.2f}% 未触冰点(≤{th:g}%)",
                "est": est["est"]}
    cand = collect_candidates(today)
    judge = (f"收盘确认 mom5={est['est']:+.2f}%" if est.get("confirmed")
             else f"预估 mom5={est['est']:+.2f}%（收盘复核为准）")
    title = f"【冰点雷达·尾盘抄底】{today} {judge} ≤ {th:g}%｜终版候选 {len(cand['dip'])+len(cand['first_board'])+len(cand['guishou'])} 只"
    body = (f"尾盘判定：{judge}。\n\n终版抄底候选（只做结构化，不接刀全市场）：\n"
            + _fmt_candidates(cand)
            + "\n\n尾盘执行口径：\n"
              "- A 类（水下爆量承接）：14:40~14:55 分批限价买入，不追盘中高点；\n"
              "- B 类（冰点日首板）：只列入观察，买入等次日晋级确认；\n"
              "- C 类（鬼手抄底）：信号为盘后口径，尾盘仅按收盘价附近的低吸价参考；\n"
              "- 若候选尾盘已自低点反弹 >2%，放弃追价，等次日低吸。"
            + RISK_NOTE)
    _broadcast(title, body)
    with _lock:
        _state["tail_sent"] = True
        _state["events"] = (_state.get("events") or []) + [{
            "time": datetime.now(SH).isoformat(timespec="seconds"),
            "kind": "tail", "est": est["est"], "dip": len(cand["dip"]),
            "first_board": len(cand["first_board"]), "guishou": len(cand["guishou"])}]
        _save()
    return {"success": True, "kind": "tail", "est": est["est"], "candidates": cand}


def confirm_from_panel(panel: dict) -> dict | None:
    """盘后情绪面板判定冰点期 → 「冰点日确认」邮件（次日低吸口径，每日一封）。"""
    _ensure_state()
    if not panel or panel.get("state") != "冰点期":
        return None
    if _state.get("confirmed"):
        return {"success": True, "reason": "已确认推送过"}
    today = _today()
    cand = collect_candidates(today)
    mom5 = panel.get("factors", {}).get("mom5")
    radar = "盘中雷达已发" if _state.get("sent") else "盘中雷达未触发（面板收盘判定）"
    title = f"【冰点日确认·抄底候选】{today} mom5={mom5}% 冰点期（×0.25）｜{radar}"
    body = ("情绪面板收盘确认今日为冰点期（超跌反转区）。\n\n"
            "次日低吸候选（只做结构化，不接刀全市场）：\n" + _fmt_candidates(cand)
            + "\n\n口径：A 类当日已验证；B 类首板需**次日晋级确认**后才有接力价值；"
              "C 类为盘后信号，次日开盘结合低开幅度使用。" + RISK_NOTE)
    _broadcast(title, body)
    with _lock:
        _state["confirmed"] = True
        _save()
    return {"success": True, "candidates": cand}


def status() -> dict:
    _ensure_state()
    with _lock:
        return {"date": _state.get("date"), "sent": _state.get("sent"),
                "tail_sent": _state.get("tail_sent"),
                "est": _state.get("est"), "confirmed": _state.get("confirmed"),
                "candidates": _state.get("candidates"), "rules": RULES}
