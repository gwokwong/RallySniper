"""场内板块 ETF 监控与策略引擎（etfwatch）。

设计依据（2026-11-28 长历史回测，结论固化于 STRATEGY_BOUNDARY.md ETF 节）：
- 主策略 S4「波动收缩突破」：布林带宽 squeeze（≤ max(6%, 前60日带宽25分位×1.1)）后
  放量突破上轨买入，收盘跌回中轨（MA20）卖出——12 组参数扫描 9~10/10 正收益、无悬崖，
  均 CAGR 9.8% / 均MDD -19.7% / Cal 0.54，显著优于买入持有与 MA20 趋势（后者 whipsaw 严重）。
- S1 趋势 / S2 轮动 / S3 情绪联动：回测证伪或过拟合，开关保留默认关。
- 约束：ETF 为 T+1（当日买入不可当日卖出），所有信号收盘确认、次日执行；
  仓位建议接入现有点火档位（全仓档 1x / 试错档 1/4x × available_capital，整百份额）。

数据：datasource.etf_history（东财 qfq → 新浪兜底）落盘 data/etf_cache/{code}.csv，
刷新 15:12（晚于个股 kline_refresh），扫描 15:20，复用 mainwave._indicators（含 VCP/布林列）。
持仓状态为纸面跟踪（state 自动按买卖信号翻转；人工实际成交以自身券商为准）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import datasource as ds, mainwave as mw, notifications, notifier, scanstore, signalstore
from .config import load_config

BASE = Path(__file__).resolve().parent.parent
CACHE_DIR = BASE / "data" / "etf_cache"
STATE_FILE = BASE / "data" / "etf_state.json"
_AUC_FILE = BASE / "data" / "etf_auction_fund.json"

_lock = threading.RLock()
_bars: dict[str, pd.DataFrame] = {}
_bars_loaded = False
_last_scan: dict[str, Any] | None = None


# ----------------------------- 状态持久化（纸面持仓） -----------------------------

def _load_state() -> dict[str, Any]:
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except Exception:  # noqa: BLE001
        pass
    return {}


def _persist_state(state: dict[str, Any]) -> None:
    """原子写纸面持仓状态。

    旧实现直接 write_text：写入中途被中断会留下半截 JSON，`_load_state` 吞掉
    解析错误返回 {} → in_position 标记全部丢失 → 持仓 ETF 的卖出预警静默失效。
    """
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"[etfwatch] 纸面持仓落盘失败: {str(exc)[:80]}")


# ----------------------------- K线缓存 -----------------------------

def _held_codes() -> set[str]:
    """持仓 ETF = 手动登记(etf_holdings) ∪ 纸面状态 in_position（系统信号买入）。"""
    cfg = load_config()
    # 统一清洗：配置里写成 'sh512480' / 512480.0 时 zfill 会产出假代码，
    # 该持仓的卖出预警就静默消失了。
    held = {c for c in (ds.norm_code(x) for x in (cfg.etf.etf_holdings or [])) if c}
    for code, rec in _load_state().items():
        if rec.get("in_position"):
            c = ds.norm_code(code)
            if c:
                held.add(c)
    return held


def _pool_codes() -> list[tuple[str, str]]:
    cfg = load_config()
    codes: list[tuple[str, str]] = []
    seen: set[str] = set()
    for it in cfg.etf.pool:
        c = ds.norm_code(it.code)
        if c and c not in seen:          # 同一只被写两遍时不要出现两行
            seen.add(c)
            codes.append((c, it.name))
        elif not c:
            print(f"[etfwatch] 池内 ETF 代码无法解析，已跳过: {it.code!r}")
    # safe_asset 可能是 'cash'（无代码），norm_code 会自然返回空串
    safe = ds.norm_code(cfg.etf.safe_asset) if cfg.etf.safe_asset else ""
    if safe and not any(c == safe for c, _ in codes):
        codes.append((safe, f"安全资产{safe}"))
    return codes


def spot_map(codes: list[str] | set[str] | None = None) -> dict[str, dict[str, Any]]:
    """整池提醒只用带时间的报价。显式指定代码的查询保留原有多源补全。"""
    if codes is None:
        quotes = ds.fresh_quote_map([c for c, _ in _pool_codes()], ds.effective_trading_date()["date"])
        return {c: {**q, "code": c, "pct": q["change_pct"], "vr": q.get("volume_ratio")} for c, q in quotes.items()}
    want = sorted({str(c).zfill(6) for c in codes})
    if not want:
        return {}
    want_set = set(want)
    out: dict[str, dict[str, Any]] = {}

    # 1) 全市场快照（东财；限流时返回空列表）。负缓存：东财失败后 5 分钟内
    #    不再撞它（akshare 限流重试单次数秒 CPU，盘中每分钟轮询经不起），
    #    直接走第 2 步腾讯按码补——池内 10 只以内，成本可忽略。
    global _EM_SPOT_FAIL_UNTIL
    if time.monotonic() >= _EM_SPOT_FAIL_UNTIL:
        try:
            em_rows = ds.etf_spot(30) or []
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 全市场ETF快照失败，改按码取数: {exc}")
            em_rows = []
        if em_rows:
            _EM_SPOT_FAIL_UNTIL = 0.0
            for x in em_rows:
                if not isinstance(x, dict):      # 上游偶发混入 None（整池画像会因此 500）
                    continue
                code = str(x.get("code") or "").zfill(6)
                if code in want_set and x.get("price"):
                    out[code] = {"code": code, "name": x.get("name"), "price": x.get("price"),
                                 "pre_close": x.get("pre_close"), "pct": x.get("pct"),
                                 "vr": x.get("vr"), "turnover": x.get("turnover"),
                                 "volume": x.get("volume"), "open": x.get("open"), "source": "eastmoney"}
        else:
            _EM_SPOT_FAIL_UNTIL = time.monotonic() + 300

    # 2) 缺失标的按码补（腾讯优先）
    missing = [c for c in want if c not in out or not out[c].get("open")]
    if missing:
        try:
            fill = ds.spot_quote_map(missing) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] ETF按码行情获取失败: {exc}")
            fill = {}
        for code, q in fill.items():
            if not isinstance(q, dict) or not q.get("price"):
                continue
            if code in out:
                out[code]["open"] = q.get("open")
                continue
            out[code] = {
                "code": code,
                "name": q.get("name"),
                "price": q.get("price"),
                "pre_close": q.get("pre_close"),
                "pct": q.get("change_pct"),
                "vr": q.get("volume_ratio"),
                "turnover": q.get("turnover"),
                "volume": q.get("volume"),
                "open": q.get("open"),
                "source": q.get("source"),
            }
    return out


def _load_bars(force: bool = False) -> dict[str, pd.DataFrame]:
    global _bars, _bars_loaded
    with _lock:
        if _bars_loaded and not force:
            return _bars
        bars: dict[str, pd.DataFrame] = {}
        for f in CACHE_DIR.glob("*.csv"):
            try:
                df = pd.read_csv(f)
                if len(df) >= 25:
                    df["date"] = df["date"].astype(str)
                    bars[f.stem] = df
            except Exception:  # noqa: BLE001
                continue
        _bars = bars
        _bars_loaded = True
        return _bars


def invalidate() -> None:
    global _bars_loaded
    with _lock:
        _bars_loaded = False


def refresh(force: bool = False) -> dict[str, Any]:
    """刷新池内 ETF 日K缓存（收盘后 15:12 定时；休市日跳过由调度器负责）。"""
    codes = _pool_codes()
    ok, fail = [], []

    def fetch_one(item: tuple[str, str]):
        code, _name = item
        f = CACHE_DIR / f"{code}.csv"
        if f.exists() and not force:
            try:
                last = pd.read_csv(f).tail(1)["date"].iloc[0]
                if str(last)[:10] >= ds.effective_trading_date()["date"]:
                    ok.append(code)
                    return
            except Exception:  # noqa: BLE001
                pass
        df = ds.etf_history(code, days=400)
        if df is None or len(df) < 25:
            fail.append(code)
            return
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        df.to_csv(f, index=False)
        ok.append(code)

    # 串行抓取（池子仅几只，秒级完成；akshare 新浪源在多线程下会崩，勿并发）
    for it in codes:
        try:
            fetch_one(it)
        except Exception:  # noqa: BLE001
            fail.append("unknown")
    invalidate()
    return {"ok": ok, "fail": fail, "total": len(codes),
            "time": datetime.now().isoformat(timespec="seconds")}


# ----------------------------- 策略判定 -----------------------------

def _squeeze(d: pd.DataFrame, cfg_etf: Any, idx: int) -> bool:
    """带宽 squeeze：带宽 ≤ max(6%, 前 win 日带宽25分位×1.1)，取 idx-1 值防前视。"""
    cs = d["close"]
    mid = cs.rolling(20).mean()
    bw = ((mid + cfg_etf.bb_std * cs.rolling(20).std(ddof=0))
          - (mid - cfg_etf.bb_std * cs.rolling(20).std(ddof=0))) / mid * 100
    q25 = bw.rolling(cfg_etf.squeeze_window, min_periods=10).quantile(0.25).shift(1)
    if idx < 1:
        return False
    v, th = float(bw.iloc[idx - 1]), float(q25.iloc[idx - 1])
    return np.isfinite(v) and (v <= max(6.0, th * 1.1) if np.isfinite(th) else v <= 6.0)


def _eval_item(code: str, name: str, df: pd.DataFrame, today: str,
               ec: Any, in_pos: bool) -> dict[str, Any] | None:
    """单标的策略评估（scan 与 status 共用，保证页面/推送/判定口径一致）。

    返回 {code,name,price,chg,date,signals,readings,flags}；数据缺失或过期返回 None。
    flags: squeeze/freeze/z20/r5/vr——页面状态标签与推送共用。
    """
    nm = name
    try:
        d = mw._indicators(df, code, nm)
    except Exception:  # noqa: BLE001
        return None
    i = len(d) - 1
    if str(d["date"].iloc[i])[:10] != today:
        return None  # 数据未到今日
    cur = d.iloc[i]
    vma5 = float(cur.get("vma5") or 0)
    vr = float(cur["volume"] / vma5) if vma5 > 0 else None
    sq = _squeeze(d, ec, i)
    breakout = bool(cur["close"] > cur["bb_up"]) and (vr is not None and vr >= ec.vol_ratio_min)
    readings = {"vcp_ratio": None if pd.isna(cur.get("vcp_ratio")) else round(float(cur["vcp_ratio"]), 2),
                "squeeze": sq, "vr": round(vr, 2) if vr else None,
                "bb_up": round(float(cur["bb_up"]), 3), "bb_mid": round(float(cur["bb_mid"]), 3)}
    sigs: list[dict[str, Any]] = []
    if ec.squeeze_enabled:
        if not in_pos and sq and breakout:
            sigs.append({"strategy": "波动收缩突破", "stage": "trigger", "stage_label": "买入",
                         "direction": "up",
                         "reasons": [f"带宽收缩后放量突破上轨{cur['bb_up']:.3f}（量比{vr}）",
                                     "回测：12组参数9-10/10正收益，均CAGR 9.8%/MDD-19.7%"]})
        elif not in_pos and sq and not breakout:
            sigs.append({"strategy": "波动收缩突破", "stage": "watch", "stage_label": "收缩观察",
                         "direction": "up",
                         "reasons": [f"带宽收缩中（未突破），站上{cur['bb_up']:.3f}且量比≥{ec.vol_ratio_min}触发"]})
        if in_pos and float(cur["close"]) < float(cur["bb_mid"]):
            sigs.append({"strategy": "波动收缩突破", "stage": "trigger", "stage_label": "卖出",
                         "direction": "down",
                         "reasons": [f"收盘跌回中轨{cur['bb_mid']:.3f}（回测离场口径）"]})
    # L1 启动日（放量破20日新高）：两级提醒链的第一级（当日收盘确认）。
    # 回测（10ETF长历史268件）：L1次日高开≥1% → T+1 +2.21%/85.2%、T+5 +8.50%（追入窗口）；
    # L1次日低开≤-1% → T+1 -3.83%/5.9%（假突破，勿接）。整体L1无增量，分层后是教科书动量结构。
    launch_l1 = False
    try:
        hi20_prev = float(df["high"].astype(float).rolling(20).max().shift(1).iloc[i])
        vr_ef = vr if vr is not None else 0.0
        launch_l1 = bool(np.isfinite(hi20_prev) and float(df["high"].iloc[i]) > hi20_prev
                         and vr_ef >= 1.5 and float(cur["pct_change"]) >= 2.0)
    except Exception:  # noqa: BLE001
        launch_l1 = False
    # 读数面板（z20/r5 恒计算；冰点与趋势标注共用）
    ma20 = float(cur["bb_mid"])
    sd20 = float(d["close"].rolling(20).std(ddof=0).iloc[i])
    r5 = float(d["close"].pct_change(5).iloc[i] * 100) if i >= 5 else 0.0
    z20 = (float(cur["close"]) - ma20) / sd20 if sd20 > 0 else 0.0
    readings["z20"] = round(z20, 2)
    readings["r5"] = round(r5, 2)
    readings["pct"] = round(float(cur["pct_change"]), 2)
    readings["launch_l1"] = launch_l1
    # 情绪冰点状态提醒（防抄底，非买入信号）：z20 与 5日跌幅双确认。
    # 2026-11-28 回测：冰点组 T+5 仅 +0.1~0.25pp 微增量、T+10 平均 -0.4~-0.6%——冰点后大概率继续弱。
    freeze = False
    if ec.freeze_note_enabled:
        freeze = bool(z20 <= float(ec.freeze_z) and r5 <= float(ec.freeze_r5))
        if freeze:
            sigs.append({"strategy": "情绪冰点", "stage": "watch", "stage_label": "冰点·勿抄底",
                         "direction": "down",
                         "reasons": [f"z20={z20:.2f}≤{ec.freeze_z} 且 5日{r5:+.1f}%≤{ec.freeze_r5}%——情绪冰点",
                                     "回测：冰点后 T+10 平均 -0.4~-0.6%，是弱不是买点，勿急于接刀"]})
    # L1 启动日提醒（两级第一级；非持仓才提醒"可追"，持仓者属持有/加仓信息不另发）
    if launch_l1 and not in_pos:
        sigs.append({"strategy": "启动日·L1", "stage": "watch", "stage_label": "放量新高启动",
                     "direction": "up",
                     "reasons": ["放量突破20日新高（量比≥1.5∧涨幅≥2%）——两级提醒第一级（当日收盘确认）",
                                 "次日口径（268件回测）：高开≥1%=追入窗口（T+1 +2.21%/85.2%，T+5 +8.5%）；"
                                 "低开≤-1%=假突破（T+1 -3.83%/5.9%，勿接）"]})
    chg = float(cur["pct_change"])
    return {"code": code, "name": nm, "price": round(float(cur["close"]), 3),
            "chg": round(chg, 2), "date": str(d["date"].iloc[i])[:10],
            "signals": sigs, "readings": readings,
            "flags": {"squeeze": sq, "freeze": freeze, "in_pos": in_pos, "launch": launch_l1}}


def scan(push: bool = True) -> dict[str, Any]:
    """收盘后扫描（S4 主策略 + 情绪冰点状态提醒）。

    提示链路三处到位：①返回值供页面「今日扫描」卡片 ②站内通知（kind=etf）
    ③邮件广播——**无论有无信号每日必推简报**（无信号日给池子快照，避免静默）。
    trigger 级经 signalstore 落盘验证；watch 级（冰点/收缩观察）仅提示不入验证闭环。
    """
    cfg = load_config()
    ec = cfg.etf
    if not ec.enabled:
        return {"success": False, "error": "ETF 监控未启用", "signals": [], "items": []}
    bars = _load_bars()
    state = _load_state()
    # 日期归一化：effective_trading_date 可能返回 YYYYMMDD（无横杠），K线日期均为 YYYY-MM-DD；
    # premium 接口（涨停池）要求 YYYYMMDD 原始格式，两个格式各自传对。
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    names = {}
    try:
        names = ds.stock_code_names()
    except Exception:  # noqa: BLE001
        pass
    ign = ds.ignition_premium(today_raw, ttl=600)
    ignited = bool(ign.get("median") is not None
                   and ign.get("median") >= float(cfg.market_regime.ignition_threshold))
    tier_factor = 1.0 if ignited else 0.25

    signals: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for code, name in _pool_codes():
        df = bars.get(code)
        if df is None:
            df = ds.etf_history(code, days=400)
            if df is None or len(df) < 25:
                continue
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            df.to_csv(CACHE_DIR / f"{code}.csv", index=False)
        rec = state.get(code) or {}
        held = code in _held_codes()
        r = _eval_item(code, name, df, today, ec, bool(rec.get("in_position")) or held)
        if r is None:
            continue
        items.append(r)
        for sig in r["signals"]:
            row = {"code": code, "name": r["name"], "strategy": sig["strategy"],
                   "stage": sig["stage"], "stage_label": sig["stage_label"],
                   "direction": sig["direction"], "price": r["price"],
                   "change_pct": r["chg"], "reasons": sig["reasons"],
                   "readings": r["readings"], "date": today}
            signals.append(row)
            if sig["stage"] == "trigger":
                rows.append(row)
        # L1 启动日 → 落 pending（次日盘中链：高开≥1%=追入窗口 / 低开≤-1%=假突破）
        lp_flag = bool(r["flags"].get("launch")) and not r["flags"]["in_pos"]
        if lp_flag:
            prev = state.get(code) or {}
            state[code] = {**prev, "launch_pending": {"date": today, "ref_price": r["price"],
                                                      "consumed": False}}
        # 纸面持仓状态翻转（按信号口径，人工实际成交以券商为准）
        for sig in r["signals"]:
            if sig["stage"] == "trigger":
                if sig["direction"] == "up" and not r["flags"]["in_pos"]:
                    state[code] = {**(state.get(code) or {}), "in_position": True,
                                   "entry_date": today, "entry_price": r["price"],
                                   "life_line": r["readings"]["bb_mid"]}
                    r["flags"]["in_pos"] = True
                elif sig["direction"] == "down" and r["flags"]["in_pos"]:
                    state[code] = {**(state.get(code) or {}), "in_position": False,
                                   "last_exit_date": today,
                                   "last_exit_price": r["price"]}
                    r["flags"]["in_pos"] = False
    _persist_state(state)

    # 池内 5 日动量排名（读数面板：rank5 = 第几强/共几只）
    ranked = sorted([it for it in items if it["readings"].get("r5") is not None],
                    key=lambda x: -x["readings"]["r5"])
    for k, it in enumerate(ranked, 1):
        it["readings"]["rank5"] = f"{k}/{len(ranked)}"

    # 仓位建议（点火档位 × available_capital，整百份额）——仅对买入 trigger
    cap = float(getattr(cfg, "available_capital", 0) or 0)
    for sig in signals:
        if sig["stage"] == "trigger" and sig["direction"] == "up" and cap > 0:
            amount = cap * tier_factor
            try:
                from . import sentimentwatch
                sp = sentimentwatch.latest() or {}
                sent_note = f"情绪面板：{sp.get('state', '--')}×{sp.get('coef', 1)}" if sp.get("state") else ""
            except Exception:  # noqa: BLE001
                sent_note = ""
            sig["alloc"] = {"tier_factor": tier_factor, "amount": round(amount, 0),
                            "shares": int(amount / sig["price"] // 100) * 100,
                            "note": "T+1：信号收盘确认、次日可买；份额按整百取整"
                                    + (f"；{sent_note}（建议展示层）" if sent_note else "")}

    if push:
        buy = [s for s in signals if s["stage"] == "trigger" and s["direction"] == "up"]
        sell = [s for s in signals if s["stage"] == "trigger" and s["direction"] == "down"]
        watch = [s for s in signals if s["stage"] == "watch"]
        frz = [s for s in signals if s["strategy"] == "情绪冰点"]
        title = (f"【ETF 监控】{today} 买入 {len(buy)} / 卖出 {len(sell)} / "
                 f"观察 {len(watch) - len(frz)} / 冰点 {len(frz)}"
                 if watch else f"【ETF 监控】{today} 买入 {len(buy)} / 卖出 {len(sell)} / 无观察信号")
        body = ""
        for s in signals:
            body += (f"\n- {s['name']}({s['code']})【{s['stage_label']}】现价{s['price']}"
                     f"：{'；'.join(s['reasons'])}")
            if s.get("alloc"):
                body += f"｜建议 {s['alloc']['shares']}股≈{s['alloc']['amount']:g}元（档位×{s['alloc']['tier_factor']}）"
        if not signals:
            body += "\n- 今日无买卖/观察信号"
        # 池子状态快照（每日必推，保证链路可见）
        body += "\n\n【池子状态·战法命中】"
        for it in items:
            tags = []
            if it["flags"]["in_pos"]:
                tags.append("持仓中")
            if it["flags"]["freeze"]:
                tags.append("❄️冰点")
            elif it["flags"]["squeeze"]:
                tags.append("收缩中")
            hits = [f"{x['stage_label']}" for x in signals if x["code"] == it["code"]]
            rk = it["readings"].get("rank5", "")
            body += (f"\n- {it['name']}({it['code']}) {it['price']} {it['chg']:+.1f}%"
                     + (f"｜动量排名{rk}" if rk else "")
                     + (f"｜{'/'.join(tags)}" if tags else "")
                     + (f"｜命中:{'/'.join(hits[:4])}" if hits else "｜无命中"))
        body += ("\n\n点火档位：" + ("全仓档×1.0" if tier_factor == 1.0 else "试错档×0.25")
                 + f"（点火溢价 {ign.get('median')}%）")
        # 明日开盘检查清单（L1 追入窗口 + 破中轨持仓），让次日 9:35 的动作有预案
        pend = [(c2, r2["launch_pending"]) for c2, r2 in state.items()
                if isinstance(r2, dict) and r2.get("launch_pending", {}).get("date") == today
                and not r2["launch_pending"].get("consumed")]
        below_mid = [(it["name"], it["code"]) for it in items
                     if it["flags"]["in_pos"] and it["readings"].get("bb_mid")
                     and it["price"] < it["readings"]["bb_mid"]]
        if pend or below_mid:
            body += "\n\n【明日开盘检查清单】"
            if pend:
                body += "\n- L1追入窗口待检（次日高开≥1%追入 / 低开≤-1%勿接）：" \
                        + "、".join(f"{c2}" for c2, _p in pend)
            if below_mid:
                body += "\n- 持仓已在中轨下方（明日收盘复核不收回 → 卖出确认）：" \
                        + "、".join(f"{n}({c2})" for n, c2 in below_mid)
        body += "\nT+1：信号收盘确认、次日执行；纸面跟踪非实际持仓，不构成投资建议。"
        try:
            notifications.add(title, body, signals, kind="etf")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, signals)
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 推送失败: {exc}")
        try:
            signalstore.record_batch(rows, source="etf")
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 信号落盘失败: {exc}")
    result = {"success": True, "date": today, "signals": signals, "items": items,
              "tier_factor": tier_factor, "state": state,
              "time": datetime.now().isoformat(timespec="seconds")}
    global _last_scan
    with _lock:
        _last_scan = result
    try:
        scanstore.save("etf", {"date": today, "signals": signals, "items": items,
                               "tier_factor": tier_factor})
    except Exception:  # noqa: BLE001
        pass
    return result


# ----------------------------- 池子 / 搜索 / 热榜 -----------------------------

def pool_add(code: str, name: str = "") -> dict[str, Any]:
    from .config import update_config
    code = str(code).zfill(6)
    cfg = load_config()
    if any(it.code == code for it in cfg.etf.pool):
        return {"success": False, "error": "已在池内"}
    if not name:
        u = ds.etf_universe()
        name = next((x["name"] for x in u if x["code"] == code), "")
    update_config({"etf": {"pool": [it.model_dump() for it in cfg.etf.pool] + [{"code": code, "name": name}]}})
    return {"success": True, "code": code, "name": name}


def pool_remove(code: str) -> dict[str, Any]:
    from .config import update_config
    code = str(code).zfill(6)
    cfg = load_config()
    remain = [it.model_dump() for it in cfg.etf.pool if it.code != code]
    if len(remain) == len(cfg.etf.pool):
        return {"success": False, "error": "不在池内"}
    update_config({"etf": {"pool": remain}})
    return {"success": True}


def search_universe(q: str, limit: int = 30) -> list[dict[str, Any]]:
    u = ds.etf_universe()
    q = str(q).strip().lower()
    if not q:
        return u[:limit]
    return [x for x in u if q in x["code"] or q in x["name"].lower()][:limit]


def hotlist(limit: int = 15) -> dict[str, Any]:
    """全市场 ETF 当日热榜（只荐不入池）：涨幅榜 + 成交量榜。"""
    u = [x for x in ds.etf_spot(3600) if x.get("price")]
    by_pct = sorted([x for x in u if x.get("pct") is not None], key=lambda x: -x["pct"])[:limit]
    by_vol = sorted([x for x in u if x.get("volume") is not None], key=lambda x: -x["volume"])[:limit]
    return {"pct": by_pct, "volume": by_vol, "n": len(u)}


def status() -> dict[str, Any]:
    cfg = load_config()
    state = _load_state()
    bars = _load_bars()
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    ec = cfg.etf
    pool = []
    held_all = _held_codes()
    for it in cfg.etf.pool:
        code = it.code.zfill(6)
        df = bars.get(code)
        st = state.get(code) or {}
        last_px = float(df["close"].iloc[-1]) if df is not None else None
        last_dt = str(df["date"].iloc[-1])[:10] if df is not None else None
        in_pos = bool(st.get("in_position")) or code in held_all
        # 成本优先级：手动登记(etf_costs) > 纸面 entry_price（系统信号买入）
        entry_px = (cfg.etf.etf_costs or {}).get(code) or st.get("entry_price")
        flags = {}
        if df is not None:
            r = _eval_item(code, it.name, df, today, ec, in_pos)
            if r:
                flags = {k: r["flags"][k] for k in ("squeeze", "freeze", "in_pos")}
                flags.update({k: r["readings"].get(k) for k in ("z20", "r5", "vr")})
                last_px, last_dt = r["price"], r["date"]
        pool.append({
            "code": code, "name": it.name, "price": last_px, "date": last_dt,
            "in_position": in_pos,
            "entry_date": st.get("entry_date"), "entry_price": entry_px,
            "life_line": st.get("life_line"),
            "pnl_pct": (round((last_px / entry_px - 1) * 100, 2)
                        if last_px and entry_px else None),
            "flags": flags,
        })
    last = _last_scan or scanstore.load("etf")
    return {"enabled": cfg.etf.enabled, "pool": pool, "last_scan": last,
            "cache_n": len(bars), "state": state}


# ----------------------------- 资金监控（盘中 60 秒级） -----------------------------
#
# 为什么单独一层：原 intraday_check 只有两条硬线（跌破中轨 / 触及上轨），
# 属于"价格触发"，不含任何资金维度——涨了不知道是谁买的，跌了不知道是谁卖的。
# 这里补的是"钱的方向"，数据全部来自现成字段，不新增外部依赖：
#   · 东财 clist f62/f184：主力净流入 / 主力净占比（大单口径，1683 只全覆盖）
#   · 腾讯 f7/f8：外盘 / 内盘（主动买 / 主动卖量拆分，相加=成交量）
#   · 腾讯 f77/f78：折溢价率 / IOPV（ETF 独有，抢筹与折价出货的直接信号）
#
# 两个必须记住的失真场景（实测 2026-11-30）：
#   1) 封板时 ABR 天然偏低——512480 涨停 +10.05%，ABR 只有 0.495，因为成交
#      都是被卖单砸出来的，排队买盘不成交。所以"封板"要单独标注，不能按 ABR 判弱。
#   2) IOPV 会滞后——159558 半导体设备ETF 显示折价 -6.36%，但同标的 159516 折价仅
#      -0.04%，是净值未更新。|溢价| > 3% 一律标"净值待更新"，不参与评分。

_FUND_ALERTED: set[str] = set()
_FUND_DATE: str | None = None
# 东财主力净流入（f62）在本机网络层不通（走代理被拒、直连被断），
# 每轮重试会白等 1.5 秒（3 次退避），所以失败后 30 分钟内不再尝试，
# 直接用腾讯内外盘口径；若哪天网络恢复，30 分钟后自动重新启用。
_EM_FUND_RETRY_AT: float = 0.0


def _fund_map() -> dict[str, dict[str, Any]]:
    global _EM_FUND_RETRY_AT
    if time.time() < _EM_FUND_RETRY_AT:
        return {}
    fm = ds.etf_fund_map()
    if not fm:
        _EM_FUND_RETRY_AT = time.time() + 1800
        print("[etfwatch] 东财主力资金不可用，30 分钟内只用腾讯口径（主动买卖+折溢价）")
    return fm


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _score_net(ratio: float | None) -> float | None:
    """主力净占比(%) → 0~100：+30% 满分、0 中性 50、−30% 零分（斜率 50/30）。"""
    if ratio is None:
        return None
    return _clamp(50 + float(ratio) * (50 / 30))


def _score_vr(vr: float | None) -> float | None:
    """量比 → 0~100：3 倍满分、1 倍中性、0.3 倍以下归零。"""
    if vr is None:
        return None
    return _clamp(50 + (float(vr) - 1) * 30)


def _score_pct(pct: float | None) -> float | None:
    """当日涨幅 → 0~100：+6% 满分、0 中性、−6% 归零。"""
    if pct is None:
        return None
    return _clamp(50 + float(pct) * (50 / 6))


def _score_premium(prem: float | None) -> float | None:
    """折溢价率(%) → 0~100：+0.8% 满分、0 中性、−0.8% 归零。"""
    if prem is None:
        return None
    return _clamp(50 + float(prem) * 60)


def _score_abr(abr: float | None) -> float | None:
    """主动买占比 → 0~100：0.60 记 90 分、0.50 中性 50、0.40 记 10 分。"""
    if abr is None:
        return None
    return _clamp(50 + (float(abr) - 0.5) * 400)


def _f(value: Any) -> float | None:
    """任意来源的数值 → 有限浮点；不能转就 None。

    上游（新浪 JSON / 腾讯文本行 / 东财）偶尔把价格给成字符串、或给 NaN/inf。
    直接 float() 会抛 ValueError，而异常在整池循环里意味着**整轮画像失败**；
    转成 None 后最坏只是这一只标的少了某个维度，不会连带其它标的。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _fmt(v: Any, spec: str = "+.1f", unit: str = "") -> str:
    """None 安全格式化。

    预警文案里任何字段都可能缺失（代理口径没有净占比、微观快照缺均价/量比），
    f-string 对 None 套 :+.1f 会抛 TypeError，而异常会被调度器吞掉 →
    整轮资金预警静默消失。所有拼进文案的数值都必须过这里。
    """
    if v is None:
        return "--"
    try:
        return f"{float(v):{spec}}{unit}"
    except (TypeError, ValueError):
        return "--"


def _grade(score: float) -> tuple[str, str]:
    if score >= 72:
        return ("strong", "强流入")
    if score >= 60:
        return ("in", "流入")
    if score >= 45:
        return ("flat", "中性")
    if score >= 32:
        return ("weak", "偏弱")
    return ("out", "流出")


def fund_profile(code: str, name: str = "", micro: dict[str, Any] | None = None,
                 fund: dict[str, Any] | None = None,
                 flow: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """单只 ETF 的资金画像：主力净流入 + 量能 + 折溢价 + 主动买卖，合成 0~100 资金分。

    取数优先级（**只有前两档是真实大单口径，才允许下"派发/吸筹"结论**）：
      1) sina      —— 新浪四档口径（超大单+大单净额）。本机唯一稳定可用的大单源，
                      且对 ETF 有效：512480 涨停日 +2.78 亿（+12.2%），与腾讯代理的
                      −0.22 亿符号完全相反——封板时成交都是被卖单砸出来的，代理口径必错。
      2) eastmoney —— 东财 clist f62（若哪天 push2 网络恢复自动启用）。
      3) proxy     —— 腾讯内外盘估算"净主动买入"，只出分数、不下背离结论。
    折溢价只在 |premium| ≤ 3% 时参与评分（超出视为 IOPV 未更新；封板时同样失真）。

    micro/fund/flow 可由调用方批量预取后传入——池内 9 只若逐只取数会变成 9 次请求，
    批量后整轮只要 1 次腾讯（微观）+ 1 批新浪（资金流，并发 0.3 秒）。
    """
    fm = fund if fund is not None else (_fund_map().get(code) or {})
    mi = micro if micro is not None else (ds.etf_micro_map([code]).get(code) or {})
    fl = flow if flow is not None else (ds.etf_flow_map([code]).get(code) or {})
    if not fm and not mi and not fl:
        return None
    # 所有数值统一过 _f：字符串/NaN 只让该维度缺失，不让整池画像抛异常
    price = _f(mi.get("price")) or _f(fl.get("price")) or _f(fm.get("price"))
    if not price:
        return None
    pct = _f(mi.get("pct")) if mi.get("pct") is not None else _f(fm.get("pct"))
    vr = _f(mi.get("vr")) if mi.get("vr") is not None else _f(fm.get("vr"))
    # 分档净额（仅新浪口径有）
    super_net = big_net = retail_net = None
    net_in: float | None = None
    net_ratio: float | None = None
    source = "tencent_proxy"
    if _f(fl.get("prime_net")) is not None and (_f(fl.get("amount")) or 0) > 0:
        net_in = _f(fl.get("prime_net"))
        amt_f = _f(fl.get("amount")) or 0.0
        net_ratio = net_in / amt_f * 100
        super_net, big_net = _f(fl.get("super_net")) or 0.0, _f(fl.get("big_net")) or 0.0
        retail_net = _f(fl.get("retail_net")) or 0.0
        source = "sina"
    elif _f(fm.get("net_in")) is not None:
        net_in, net_ratio, source = _f(fm.get("net_in")), _f(fm.get("net_ratio")), "eastmoney"
    elif mi.get("out_vol") is not None and mi.get("in_vol") is not None:
        # 腾讯代理：净主动买入额 =（外盘−内盘）× 手数 × 100 × 均价
        diff = (_f(mi["out_vol"]) or 0.0) - (_f(mi["in_vol"]) or 0.0)
        avg = _f(mi.get("avg_price")) or price
        net_in = diff * 100 * avg
        amt = _f(mi.get("amount")) or 0.0
        net_ratio = (net_in / amt * 100) if amt > 0 else None
        source = "tencent_proxy"
    prem = _f(mi.get("premium"))
    abr = _f(mi.get("abr"))
    gap_avg = _f(mi.get("gap_to_avg"))
    pct_v = _f(pct) or 0.0
    # 封板判定（价格贴当日最高且涨幅接近 ETF 涨幅上限）
    _high = _f(mi.get("high"))
    sealed = bool(pct_v >= 9.3 and _high and abs(price - _high) < 1e-6)

    # ---- 加权合成（缺失维度自动归一化，保证池内/全局可比）----
    # 腾讯代理口径（东财限流时的兜底）只覆盖"主动买−主动卖"，不区分单笔大小，
    # 与东财大单口径差距大：512480 涨停日东财主力 +5.09 亿，腾讯代理算出 −0.22 亿
    # （封板时成交都是被卖单砸出来的）。所以代理口径的净额权重砍半，避免误报卖出。
    real_flow = source in ("sina", "eastmoney")
    net_w = 0.50 if real_flow else 0.22
    pct_w = 0.20 if real_flow else 0.48
    if sealed:
        # 封板时涨幅已经饱和（+10% 恒等于满分），信息量转移到"净流入能不能封住"
        pct_w = 0.05
        net_w = 0.65 if real_flow else 0.35
    parts: list[tuple[float, float]] = []
    for w, s in ((net_w, _score_net(net_ratio)), (0.18, _score_vr(vr)), (pct_w, _score_pct(pct_v))):
        if s is not None:
            parts.append((w, s))
    # 封板时 IOPV 与 ABR 同时失真（净值未更新、成交被卖单砸出），两者都不参与评分
    prem_ok = prem is not None and abs(float(prem)) <= 3.0 and not sealed
    if prem_ok:
        sp = _score_premium(prem)
        if sp is not None:
            parts.append((0.12, sp))
    if abr is not None and not sealed:
        sa = _score_abr(abr)
        if sa is not None:
            parts.append((0.10, sa))
    score = sum(w * s for w, s in parts) / sum(w for w, _ in parts) if parts else 50.0
    grade, grade_label = _grade(score)

    # ---- 标签：背离信号优先于分数（这才是真正有价值的）----
    tags: list[str] = []
    action = "hold"
    nr = float(net_ratio or 0)
    if sealed:
        tags.append("封板中（ABR 失真，看次日承接）")
    # 背离只在真实大单口径（新浪四档 / 东财 f62）下成立；腾讯代理口径不区分单笔大小，
    # 涨停日甚至会给出相反符号，所以代理数据只出分数、不下"派发/吸筹"结论。
    # 另加成交额门槛：净占比的分母是成交额，成交 1500 万的标的流出 154 万就是 -10%，
    # 噪声会被当成派发信号（实测 516190 传媒ETF 流出仅 0.01 亿却判"拉高派发"）。
    amt_yi = float(fm.get("amount") or fl.get("amount") or mi.get("amount") or 0) / 1e8
    diverged = False
    if real_flow and amt_yi >= 0.3:
        if pct_v > 1.5 and nr < -3.0:
            tags.append("拉高派发")
            action = "sell_watch"
            diverged = True
        elif pct_v < -1.0 and nr > 3.0:
            tags.append("逆势吸筹")
            action = "buy_watch"
            diverged = True
    if not diverged and not sealed:
        if score >= 72 and (gap_avg is None or gap_avg >= 0):
            action = "buy_watch"
        elif score <= 32 and (gap_avg is None or gap_avg < 0):
            action = "sell_watch"
    if prem is not None and abs(float(prem)) > 3.0:
        tags.append(f"净值待更新（溢价{float(prem):+.1f}%）")
    elif sealed:
        # 封板时价格贴在涨停价、套利盘无法申赎，折溢价不反映真实买卖意愿
        # （512480 涨停日显示 −2.03%，属正常现象，不能读成"折价出货"）
        pass
    elif prem is not None and float(prem) >= 0.5:
        tags.append("溢价抢筹")
    elif prem is not None and float(prem) <= -0.8:
        tags.append("折价出货")
    if (mi.get("weicha") is not None and (mi.get("volume") or 0) > 0
            and float(mi["weicha"]) > float(mi["volume"]) * 0.005):
        tags.append("买盘挂单占优")

    flow_amt = _f(fl.get("amount"))  # 上游可能给 inf/字符串；且键可能缺失
    return {
        "code": code, "name": name or mi.get("name") or fl.get("name") or fm.get("name") or code,
        "price": round(float(price), 4), "pct": round(pct_v, 2),
        "vr": round(float(vr), 2) if vr is not None else None,
        "net_in_yi": round(float(net_in) / 1e8, 2) if net_in is not None else None,
        "net_ratio": round(nr, 2) if net_ratio is not None else None,
        # 分档净额（仅新浪四档口径有值，用于区分"超大单在扫"还是"大单在接"）
        "super_net_yi": round(super_net / 1e8, 2) if super_net is not None else None,
        "big_net_yi": round(big_net / 1e8, 2) if big_net is not None else None,
        "retail_net_yi": round(retail_net / 1e8, 2) if retail_net is not None else None,
        "flow_amt_yi": round(flow_amt / 1e8, 2) if flow_amt is not None else None,
        "abr": round(float(abr), 3) if abr is not None else None,
        "premium": round(float(prem), 2) if prem is not None else None,
        "gap_to_avg": round(float(gap_avg), 2) if gap_avg is not None else None,
        "amount_yi": round(amt_yi, 2),
        "score": round(score, 1), "grade": grade, "grade_label": grade_label,
        "tags": [t for t in tags if t], "action": action, "source": source,
    }


def _source_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """整批口径汇总：让「降级到代理口径」在当前屏幕上可见。

    代理口径不区分单笔大小，封板时会给出相反符号（512480 涨停日 ±符号相反）。
    如果界面不标出当前用的是哪一档，用户会把代理分数当成真实资金判断——
    这是本层最危险的静默降级，所以必须随结果一起返回。
    """
    srcs = [str(x.get("source") or "") for x in items]
    if not srcs:
        return {"source": "none", "degraded": False, "real_ratio": 0.0}
    real = sum(1 for s in srcs if s in ("sina", "eastmoney"))
    if real == len(srcs):
        return {"source": srcs[0], "degraded": False, "real_ratio": 1.0}
    return {"source": "mixed" if real else "tencent_proxy",
            "degraded": True, "real_ratio": round(real / len(srcs), 2)}


def fund_scan(scope: str = "pool", top: int = 20) -> dict[str, Any]:
    """资金扫描：pool=池内（含持仓）／global=全市场资金榜。

    全市场口径按成交额前 400 只（东财一页 100 条），先按资金分排，再给前 top 只
    补腾讯微观结构（溢价/ABR）——全局榜单加溢价才有意义，否则只看"谁成交大"。
    冷却：同一标的 5 分钟内不重复计入提醒（由 fund_alerts 负责去重）。
    """
    if scope == "global":
        # 全市场：新浪列表（1743 只）取成交额前 top*15 只 + 腾讯微观，
        # 再对成交额靠前的候选补真实大单资金流（并发 12，约 2 秒）。
        # 资金榜 Top20 必然落在高成交额里，所以只精算前 120 只，不必扫全市场。
        snap = ds.etf_flow_snapshot(top=max(200, top * 15)) or {}
        cand = [(code, m) for code, m in snap.items()
                if isinstance(m, dict)                     # 上游混入 None 时整榜会 500
                and not m.get("is_cash") and (_f(m.get("amount")) or 0) >= 5e7]
        cand.sort(key=lambda x: -(_f(x[1].get("amount")) or 0.0))
        cand = cand[:max(120, top * 6)]
        flow_all = ds.etf_flow_map([c for c, _ in cand], workers=12)
        rows = []
        for code, m in cand:
            p = fund_profile(code, m.get("name", ""), micro=m, fund={},
                             flow=flow_all.get(code) or {})
            if not p:
                continue
            rows.append(p)
        rows.sort(key=lambda r: -r["score"])
        return {"scope": "global", "n": len(rows), "items": rows[:top],
                "time": datetime.now().isoformat(timespec="seconds"),
                **_source_summary(rows)}

    # 池内（含手动持仓中的 ETF）——批量取数：1 次腾讯微观 + 1 批新浪资金流（并发 0.3 秒）
    pool = _pool_codes()
    codes = [c for c, _ in pool]
    names = dict(pool)
    held = _held_codes()
    micro = ds.validated_quotes(ds.etf_micro_map(codes), ds.effective_trading_date()["date"])
    flow_all = ds.etf_flow_map(codes)
    # 新浪口径已覆盖 80% 以上标的时就不再碰东财：本机 push2 不通，
    # 每次尝试要白等 3 次重试（约 1.5 秒），对 60 秒轮询是纯损耗。
    fm_all = {} if len(flow_all) >= max(1, int(len(codes) * 0.8)) else _fund_map()
    items = []
    for code in codes:
        if code not in micro:
            continue
        micro[code]["pct"] = micro[code]["change_pct"]
        p = fund_profile(code, names.get(code, ""),
                         micro=micro.get(code) or {}, fund=fm_all.get(code) or {},
                         flow=flow_all.get(code) or {})
        if not p:
            continue
        p["in_position"] = code in held
        items.append(p)
    items.sort(key=lambda r: -r["score"])
    return {"scope": "pool", "n": len(items), "items": items,
            "time": datetime.now().isoformat(timespec="seconds"),
            **_source_summary(items)}


def fund_alerts() -> dict[str, Any]:
    """资金驱动的盘中提醒（与 intraday_check 并行，但独立去重）。

    只在"状态跃迁"时提醒一次，不做每轮重复：
      · 买入候选：资金分 ≥72 且站上分时均价（或"逆势吸筹"背离）→ 提示关注；
      · 卖出预警：持仓 +（"拉高派发"背离 或 资金分 ≤32 且跌破均价 或 折价出货）。
    涨停封板标的只提示"封板"，不发买入信号——封板时 ABR/资金分都会失真。
    """
    global _FUND_DATE
    cfg = load_config()
    if not cfg.etf.enabled or not getattr(cfg.etf, "fund_enabled", True):
        return {"success": False, "error": "未启用", "alerts": []}
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    if _FUND_DATE != today:
        _FUND_ALERTED.clear()
        _FUND_DATE = today
    res = fund_scan("pool")
    alerts: list[dict[str, Any]] = []
    for it in res["items"]:
        code = it["code"]
        if it.get("in_position"):
            reason = None
            if "拉高派发" in it["tags"]:
                reason = (f"涨{_fmt(it['pct'], '+.1f', '%')} 但主力净流出 "
                          f"{_fmt(it['net_in_yi'], '+.2f', '亿')}"
                          f"（净占比{_fmt(it['net_ratio'], '+.1f', '%')}）——拉高派发")
            elif it["score"] <= 32 and (it.get("gap_to_avg") is not None and it["gap_to_avg"] < 0):
                reason = (f"资金分{_fmt(it['score'], '.1f')}（{it['grade_label']}）"
                          f"且跌破分时均价{_fmt(it['gap_to_avg'], '+.2f', '%')}")
            elif "折价出货" in it["tags"]:
                reason = f"场内折价 {_fmt(it['premium'], '+.2f', '%')}，卖压强于净值"
            if reason and f"{code}:fund_sell" not in _FUND_ALERTED:
                _FUND_ALERTED.add(f"{code}:fund_sell")
                alerts.append({**it, "direction": "down", "kind": "资金卖出", "reason": reason})
            continue
        if "封板中（ABR 失真，看次日承接）" in it["tags"]:
            if f"{code}:fund_seal" not in _FUND_ALERTED:
                _FUND_ALERTED.add(f"{code}:fund_seal")
                ney = it.get("net_in_yi")
                flow = (f"主力净流入 {_fmt(ney, '+.2f', '亿')}" if (ney or 0) > 0
                        else f"但主动卖压 {_fmt(abs(ney or 0), '.2f', '亿')}（封板未消化）")
                alerts.append({**it, "direction": "up", "kind": "封板提示",
                               "reason": f"已封板（{_fmt(it['pct'], '+.1f', '%')}），{flow}——"
                                         f"次日看竞价承接，不在板上追"})
            continue
        # 真实大单口径（新浪四档 / 东财 f62）门槛 72；
        # 代理口径（腾讯内外盘）不区分单笔大小、封板时符号会反，门槛提到 78，
        # 宁可漏报也不误报买入；但保留一条"主动买显著占优"的通道（ABR≥0.58 且分数≥70），
        # 否则代理口径下会长期静默。
        thr = 72 if it.get("source") in ("sina", "eastmoney") else 78
        strong_abr = (it.get("abr") is not None and float(it["abr"]) >= 0.58
                      and it["score"] >= 70)
        if "逆势吸筹" in it["tags"] and f"{code}:fund_buy" not in _FUND_ALERTED:
            _FUND_ALERTED.add(f"{code}:fund_buy")
            alerts.append({**it, "direction": "up", "kind": "逆势吸筹",
                           "reason": f"跌{_fmt(it['pct'], '+.1f', '%')} 但主力净流入 "
                                     f"{_fmt(it['net_in_yi'], '+.2f', '亿')}"
                                     f"（净占比{_fmt(it['net_ratio'], '+.1f', '%')}、"
                                     f"量比{_fmt(it['vr'], '.2f')}）——逆势吸筹"})
        elif ((it["score"] >= thr or strong_abr)
              and (it.get("gap_to_avg") is not None and it["gap_to_avg"] >= 0)
              and f"{code}:fund_buy" not in _FUND_ALERTED):
            _FUND_ALERTED.add(f"{code}:fund_buy")
            alerts.append({**it, "direction": "up", "kind": "资金流入",
                           "reason": f"资金分{_fmt(it['score'], '.1f')}｜主力净流入 "
                                     f"{_fmt(it['net_in_yi'], '+.2f', '亿')}"
                                     f"（净占比{_fmt(it['net_ratio'], '+.1f', '%')}）｜"
                                     f"量比{_fmt(it['vr'], '.2f')}｜"
                                     f"站上分时均价{_fmt(it['gap_to_avg'], '+.2f', '%')}"})
    if alerts and push_notify_enabled(cfg):
        title = f"【ETF 资金预警】{datetime.now().strftime('%H:%M')} {len(alerts)} 条"
        body = ""
        for a in alerts:
            body += f"\n- {a['name']}({a['code']})【{a['kind']}】现价{a['price']}｜{a['reason']}"
        srcs = {a.get("source") for a in alerts}
        src_label = ("新浪四档大单" if srcs == {"sina"}
                     else "腾讯内外盘代理（仅参考）" if srcs == {"tencent_proxy"}
                     else "新浪四档大单/腾讯代理（混口径，以条目来源为准）")
        body += (f"\n\n口径：主力净流入＝{src_label}；ABR＝主动买占比；溢价＝场内价/IOPV−1。\n"
                 "ETF 为 T+1，当日买入不可当日卖出；封板标的只做次日承接判断。")
        try:
            notifications.add(title, body, [], kind="etf")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, [])
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 资金预警推送失败: {exc}")
    return {"success": True, "date": today, "alerts": alerts, "checked": res["n"],
            "time": res["time"]}


# ----------------------------- 竞价资金判断（9:25） -----------------------------

def _auc_layer(gap: float, share_ratio: float | None) -> tuple[str, str, str]:
    """ETF 竞价量价分层 → (标签, 提示, 动作)。

    与个股竞价矩阵的区别：ETF 有折溢价与套利盘，且 T+1 当日买入不可卖，
    所以"高开抢筹"对 ETF 不是买点而是"次日承接观察点"；
    真正可操作的是"平开放量"（当日买入成本接近净值）与"低开放量"（承接）。
    share_ratio = 竞价成交量 / 昨日全天成交量（%），衡量竞价参与度。
    """
    r = share_ratio
    rs = f"竞价量占昨量{r:.1f}%" if r is not None else "竞价量占昨量--"
    heavy = r is not None and r >= 2.0
    light = r is not None and r < 0.6
    if gap >= 2.5:
        if heavy:
            return ("高开抢筹·强", f"{rs}——资金抢跑，但 T+1 当日买入成本高，等开盘回踩均价", "watch")
        if light:
            return ("高开缩量·虚", f"{rs}——无量高开，冲高回落概率大", "avoid")
        return ("高开·量中性", f"{rs}——看开盘后能否站稳分时均价", "watch")
    if gap >= 0.8:
        if heavy:
            return ("高开放量·承接", f"{rs}——承接良好，回踩均价可分批", "watch")
        return ("温和高开", f"{rs}——量价中性", "hold")
    if gap > -0.8:
        if heavy:
            return ("平开放量★", f"{rs}——最强组合：竞价有量、成本贴近净值，当日可布局", "buy")
        if light:
            return ("平开缩量", f"{rs}——参与度低，等盘中资金确认", "hold")
        return ("平开·量中性", f"{rs}——等 10:00 前资金方向", "hold")
    if gap > -2.5:
        if heavy:
            return ("低开放量·承接", f"{rs}——恐慌盘有承接，等翻红再跟", "watch")
        return ("小幅低开", f"{rs}——弱势观察", "hold")
    if heavy:
        return ("深低开放量·出逃", f"{rs}——竞价放量杀跌，持仓者优先减", "sell")
    return ("深低开缩量", f"{rs}——无量阴跌，规避", "avoid")


def auction_fund(push: bool = True) -> dict[str, Any]:
    """9:25 集合竞价资金判断：池内每只 ETF 的竞价量占比 + 高开幅度 + 折溢价。

    数据口径：9:25 时连续竞价还没开始，腾讯行情的成交量(f6)/成交额(f37)
    就是竞价成交，所以直接读即可；昨日成交量取 ETF 日线缓存最后一根（today 之前）。
    这里用"竞价量/昨日全天量"而不是金额占比——ETF 价格低、份额大，
    份额比在不同价位 ETF 之间更可比。
    """
    cfg = load_config()
    ec = cfg.etf
    if not ec.enabled or not getattr(ec, "auction_enabled", True):
        return {"success": False, "error": "未启用", "items": []}
    today_raw = ds.effective_trading_date()["session_date"]
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    # 时段守卫：只有 9:15–9:35 之间，腾讯的成交量(f6)才等于"竞价成交"；
    # 9:35 之后它是全天累计量，拿它算"竞价量占昨量"会得到 100%+ 的荒谬值。
    hm = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%H:%M")
    window_ok = "09:15" <= hm <= "09:35"
    if not window_ok:
        try:
            last = json.loads(_AUC_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            last = {}
        has_today = last.get("date") == today and bool(last.get("items"))
        note = (f"当前 {hm} 不在竞价窗口（9:15–9:35）；"
                + (f"以下为 {str(last.get('time', ''))[11:16]} 的竞价快照，收盘后无法回溯竞价量"
                   if has_today else "今日暂无竞价快照（9:26 自动生成并推送）"))
        return {"success": True, "date": today, "window_ok": False,
                "items": last.get("items", []) if has_today else [], "note": note}
    pool = _pool_codes()
    if not pool:
        return {"success": True, "items": [], "date": today}
    micro = ds.validated_quotes(ds.etf_micro_map([c for c, _ in pool]), today, auction=True)
    bars = _load_bars()
    held = _held_codes()
    items: list[dict[str, Any]] = []
    for code, name in pool:
        m = micro.get(code) or {}
        price, pre = m.get("price"), m.get("pre_close")
        if not price or not pre:
            continue
        gap = (float(price) / float(pre) - 1) * 100
        auc_vol = (float(m.get("volume") or 0)) * 100     # 手 → 份
        prev_vol = None
        df = bars.get(code)
        if df is not None:
            hist = df[df["date"].astype(str).str[:10] < today]
            if len(hist):
                prev_vol = float(hist["volume"].iloc[-1])
        ratio = (auc_vol / prev_vol * 100) if (prev_vol and prev_vol > 0) else None
        label, note, advice = _auc_layer(gap, ratio)
        if code in held and advice in ("sell", "avoid"):
            advice = "sell"
        items.append({"code": code, "name": name or m.get("name", code),
                      "price": round(float(price), 4), "gap": round(gap, 2),
                      "auc_vol_wan": round(auc_vol / 1e4, 1),
                      "share_ratio": round(ratio, 2) if ratio is not None else None,
                      "premium": m.get("premium"),
                      "layer": label, "note": note, "advice": advice,
                      "in_position": code in held})
    items.sort(key=lambda x: (-(x["gap"] or 0)))
    result = {"success": True, "date": today, "window_ok": True, "items": items,
              "time": datetime.now().isoformat(timespec="seconds")}
    try:  # 落盘：收盘后页面仍能看到"今天的竞价长什么样"
        # 原子写：进程若在写一半时被杀，半截 JSON 会让下次读取全部失效。
        _tmp = _AUC_FILE.with_name(_AUC_FILE.name + ".tmp")
        _tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        _tmp.replace(_AUC_FILE)
    except Exception:  # noqa: BLE001
        pass
    act = [x for x in items if x["advice"] in ("buy", "sell", "watch")]
    if push and items and push_notify_enabled(cfg):
        title = f"【ETF 竞价资金·{datetime.now().strftime('%H:%M')}】{len(act)} 只值得看"
        body = ""
        for x in items:
            body += (f"\n- {x['name']}({x['code']}) 竞价{x['gap']:+.2f}%｜{x['layer']}｜"
                     f"量{x['auc_vol_wan']}万份｜{x['note']}"
                     + ("｜【持仓】" if x["in_position"] else ""))
        body += ("\n\nETF 为 T+1：竞价高开不等于当日买点；"
                 "「平开放量」是唯一成本贴近净值的可布局形态。")
        try:
            notifications.add(title, body, [], kind="etf")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, [])
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 竞价资金推送失败: {exc}")
    return result


# ----------------------------- 盘中预警（每5分钟） -----------------------------

_intraday_alerted: set[str] = set()
_intraday_date: str | None = None
_EM_SPOT_FAIL_UNTIL = 0.0                # 东财全市场快照负缓存（monotonic 时点）
_intraday_peak: dict[str, float] = {}
_alert_buffer: list[dict[str, Any]] = []  # 碎片预警缓冲（合并推送降噪）
_buffer_since: float | None = None
_buffer_delivery: set[str] = set()
_buffer_batch: list[dict[str, Any]] = []
_vwap_side: dict[str, str] = {}          # code -> above/at/below（分时均线攻防状态）
_spot_fail_streak = 0                    # 行情源连续失败轮数（降级自愈告警用）
_degrade_alerted_date: str | None = None


def _warn_if_no_quote(pool: list[tuple[str, str]], spot: dict[str, dict[str, Any]],
                      today: str) -> None:
    """整池取不到行情时报警：宁可发一条「数据源挂了」，也不要让人以为今天没信号。

    盘中预警的静默失效是最危险的失败模式——界面正常、进程正常、邮件为零，
    用户会误判成「今天没有买卖点」。所以只要整池行情为空就明确告警一次（每日一次）。
    """
    if not pool:
        return
    if any((spot.get(c) or {}).get("price") for c, _ in pool):
        return
    key = f"noquote:{today}"
    if key in _intraday_alerted:
        return
    _intraday_alerted.add(key)
    title = "【ETF 盘中预警·行情中断】整池取不到实时价，预警本轮停摆"
    body = (f"{today} 池内 {len(pool)} 只 ETF 全部取不到实时价，本轮盘中买卖预警已跳过。\n"
            f"常见原因：行情源限流、网络中断、交易时段判断错误。\n"
            f"数据恢复后自动继续，无需重启；若持续收到本条，请检查服务器网络。")
    try:
        cfg = load_config()
        notifications.add(title, body, [], kind="etf")
        if cfg.notification:
            notifier.broadcast(cfg.notification, title, body, [])
        print(f"[etfwatch] 整池无行情告警已发送（{len(pool)} 只）")
    except Exception as exc:  # noqa: BLE001
        print(f"[etfwatch] 无行情告警发送失败: {exc}")


def intraday_check() -> dict[str, Any]:
    """盘中预警层（预警≠确认，执行以 15:20 收盘复核为准）：

    - 卖出预警：纸面持仓标的盘中跌破中轨（昨日锚定口径）——持仓者当日可卖，高价值；
    - 买入预警：未持仓标的盘中触及突破位（现价 ≥ 上轨×99.5%）——当日买入 T+1 次日起可卖。
    每标的每方向每日至多一次（防刷屏）； Bands 锚定昨日收盘，与 freeze_intraday 同口径。
    """
    global _intraday_date, _intraday_peak, _vwap_side, _buffer_since
    cfg = load_config()
    ec = cfg.etf
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    if _intraday_date != today:
        _intraday_alerted.clear()
        _intraday_peak.clear()
        _intraday_date = today
        _alert_buffer.clear()
        _buffer_since = None
        _buffer_delivery.clear()
        _buffer_batch.clear()
    spot = spot_map()  # 按码取数（腾讯优先），东财限流不再整段静默
    _warn_if_no_quote(_pool_codes(), spot, today)
    # 行情源降级自愈告警：连续失败≥2轮 → 当日首次推送降级警报；恢复后推送恢复通知。
    # 今晨教训（2026-11-30）：东财限流使预警整段静默，必须让系统"生病自己喊"。
    global _spot_fail_streak, _degrade_alerted_date
    if not spot:
        _spot_fail_streak += 1
        if _spot_fail_streak >= 2 and _degrade_alerted_date != today:
            _degrade_alerted_date = today
            try:
                notifications.add(f"【⚠️行情源降级】{today} ETF盘中预警暂停", 
                                  "东财+腾讯行情源连续2轮不可用，ETF盘中买卖预警暂停直到恢复。"
                                  "个股预警不受影响。恢复后会再通知。", [], kind="etf")
                if load_config().notification:
                    notifier.broadcast(load_config().notification, 
                                       f"【⚠️行情源降级】{today} ETF盘中预警暂停",
                                       "东财+腾讯均不可用，恢复后自动通知。", [])
            except Exception:  # noqa: BLE001
                pass
    else:
        if _spot_fail_streak >= 2 and _degrade_alerted_date == today:
            _degrade_alerted_date = None
            try:
                notifications.add(f"【✅行情源恢复】{today} ETF盘中预警重新上线",
                                  "行情源已恢复，ETF盘中买卖预警继续。", [], kind="etf")
            except Exception:  # noqa: BLE001
                pass
        _spot_fail_streak = 0
    bars = _load_bars()
    state = _load_state()
    # L1 pending 激活窗口：pending.date == 今日的上一交易日（次日才有效，过期作废）
    try:
        from . import replay as rp
        _tds = rp.trading_dates()
        earlier = [d for d in _tds if str(d).replace("-", "")[:8] < today.replace("-", "")]
        prev_td = earlier[-1] if earlier else None
    except Exception:  # noqa: BLE001
        prev_td = None
    alerts: list[dict[str, Any]] = []
    dirty = False
    item_map = {it.code: it for it in ec.pool}
    for code, name in _pool_codes():
        q = spot.get(code)
        it = item_map.get(code) or item_map.get(str(code).zfill(6))
        # 手动盯盘线：与布林带数据无关，只要有实时价就独立判定（用户自定义操作纪律）
        if q and q.get("price") and it is not None and _f(it.alert_below):
            _line = _f(it.alert_below)
            _live_c = _f(q.get("price"))
            if _live_c and _live_c <= _line and f"{code}:custom_below" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:custom_below")
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                               "kind": "📌手动盯盘线触发", "price": _live_c, "line": round(_line, 3),
                               "note": it.alert_below_note or "跌破你设定的手动操作线——按纪律执行"})
        df = bars.get(code)
        if not q or not q.get("price") or df is None:
            continue
        hist = df[df["date"].astype(str).str[:10] < today]  # 昨日锚定
        if len(hist) < 20:
            continue
        c = hist["close"].astype(float)
        mid = float(c.rolling(20).mean().iloc[-1])
        up = float((c.rolling(20).mean() + ec.bb_std * c.rolling(20).std(ddof=0)).iloc[-1])
        live = _f(q.get("price"))
        if not live or not (mid > 0):
            continue  # 价格/中轨异常时跳过单只，不影响整池
        rec = state.get(code) or {}
        in_pos = bool(rec.get("in_position")) or code in _held_codes()
        # ===== 持仓保护三预警：浮盈回撤兑现 / 冲高兑现区 / 盘中急跌（锚点=昨收）=====
        if in_pos:
            yclose = float(c.iloc[-1])
            peak = max(_intraday_peak.get(code, live), live)
            _intraday_peak[code] = peak
            peak_pct = (peak / yclose - 1) * 100 if yclose > 0 else 0.0
            dd = (peak - live) / peak * 100 if peak > 0 else 0.0
            live_pct = (live / yclose - 1) * 100 if yclose > 0 else 0.0
            if ec.trail_enabled and peak_pct >= ec.trail_profit_min and dd >= ec.trail_drawdown \
                    and f"{code}:trail" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:trail")
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                               "kind": "🎯冲高回落·兑现提醒", "price": live, "line": round(peak, 3),
                               "note": f"盘中高点{peak:.3f}（较昨收+{peak_pct:.1f}%）后回落{dd:.1f}%——"
                                       f"板块ETF冲高回吐最常见形态，浮盈兑现窗口"})
            elif ec.spike_enabled and live_pct >= ec.spike_pct \
                    and f"{code}:spike" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:spike")
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                               "kind": "🔥冲高兑现区", "price": live, "line": round(yclose, 3),
                               "note": f"较昨收急涨{live_pct:+.1f}%≥{ec.spike_pct:g}%——兑现区口径"
                                       f"（急拉后回落概率大，持仓者可部分兑现）"})
            elif ec.rapid_enabled and live_pct <= -float(ec.rapid_drop_pct) \
                    and f"{code}:rapid" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:rapid")
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                               "kind": "⚡盘中急跌预警", "price": live, "line": round(yclose, 3),
                               "note": f"较昨收{live_pct:+.1f}%（门槛-{ec.rapid_drop_pct:g}%）——持仓者当日可卖，"
                                       f"跌破中轨{mid:.3f}则升级为卖出预警"})
        # 分时均线（VWAP）防线：失守=日内转弱 / 收复=分歧强承接（日内转强标记）
        if ec.vwap_enabled and in_pos:
            vi = ds.etf_minute_vwap(code)
            if vi and vi.get("vwap"):
                vw = float(vi["vwap"])
                buf = ec.vwap_buffer_pct / 100.0
                side = "below" if live < vw * (1 - buf) else ("above" if live > vw * (1 + buf) else "at")
                prev_side = _vwap_side.get(code)
                if prev_side and prev_side != side and side in ("above", "below"):
                    if side == "below":
                        alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                                       "kind": "📉分时均线失守", "price": live, "line": round(vw, 3),
                                       "note": f"跌破当日VWAP{vw:.3f}（缓冲{ec.vwap_buffer_pct:g}%）——日内转弱，"
                                               f"关注中轨卖出线{mid:.3f}"})
                    else:
                        alerts.append({"code": code, "name": name or q.get("name", code), "direction": "up",
                                       "kind": "📈分时均线收复", "price": live, "line": round(vw, 3),
                                       "note": "收复当日VWAP——分歧后收回=日内转强（承接教学口径）"})
                if side != "at" or prev_side is None:
                    _vwap_side[code] = side
        # ===== L1 两级提醒第二级（次日盘中）=====
        rec_lp = state.get(code) or {}
        lp = rec_lp.get("launch_pending") or {}
        if prev_td and lp.get("date") == prev_td and not lp.get("consumed"):
            ref = float(lp.get("ref_price") or 0)
            opening = _f(q.get("open"))
            previous_close = _f(q.get("pre_close")) or ref
            gap = ((opening / previous_close - 1) * 100
                   if opening and previous_close > 0 else 0.0)
            if gap >= 1.0 and f"{code}:launch_go" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:launch_go")
                lp["consumed"] = True
                dirty = True
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "up",
                               "kind": "🚀追入窗口", "price": live, "line": round(ref, 3),
                               "note": f"L1放量新高次日高开{gap:+.1f}%（≥1%）——回测该层 T+1 +2.21%/85.2%、"
                                       f"T+5 +8.5%；T+1当日买次日起可卖，破L1收盘{ref:.3f}离场"})
            elif gap <= -1.0 and f"{code}:launch_no" not in _intraday_alerted:
                _intraday_alerted.add(f"{code}:launch_no")
                lp["consumed"] = True
                dirty = True
                alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                               "kind": "⚠️假突破·勿接", "price": live, "line": round(ref, 3),
                               "note": f"L1次日低开{gap:+.1f}%（≤-1%）——回测该层 T+1 -3.83%/胜率5.9%，勿接刀"})
        if in_pos and live < mid and f"{code}:sell" not in _intraday_alerted:
            _intraday_alerted.add(f"{code}:sell")
            alerts.append({"code": code, "name": name or q.get("name", code), "direction": "down",
                           "kind": "卖出预警", "price": live, "line": round(mid, 3),
                           "note": f"盘中跌破中轨{mid:.3f}（持仓者当日可卖）；收盘复核确认后次日执行"})
        elif not in_pos and live >= up * 0.995 and f"{code}:buy" not in _intraday_alerted:
            _intraday_alerted.add(f"{code}:buy")
            alerts.append({"code": code, "name": name or q.get("name", code), "direction": "up",
                           "kind": "买入预警", "price": live, "line": round(up, 3),
                           "note": f"盘中触及突破位{up:.3f}；若收盘确认（≥上轨）次日执行买入"})
    if dirty:
        _persist_state(state)
    # 每轮都检查超时，单条预警也能在安静轮询中发送。
    if alerts:
        for alert in alerts:
            alert["quote_time"] = spot[alert["code"]].get("quote_time")
        _alert_buffer.extend(alerts)
        if _buffer_since is None:
            _buffer_since = datetime.now().timestamp()
    _flush_intraday_buffer(cfg)
    return {"success": True, "date": today, "alerts": alerts, "checked": len(_pool_codes())}


def _flush_intraday_buffer(cfg, force=False):
    global _buffer_since
    if not _alert_buffer or not push_notify_enabled(cfg):
        return
    now_s = datetime.now().timestamp()
    if not force and len(_alert_buffer) < 3 and (_buffer_since is None or now_s - _buffer_since < 900):
        return
    if not _buffer_batch:
        _buffer_batch.extend(_alert_buffer)
    title = (f"【ETF 盘中预警·合并】{datetime.now().strftime('%H:%M')} "
             f"{len(_buffer_batch)} 条（预警≠确认，收盘复核为准）")
    lines = []
    for a in _buffer_batch:
        stamp = a.get("quote_time")
        when = f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:]} " if stamp else ""
        lines.append(f"- {a['name']}({a['code']})【{a['kind']}】{when}触发价{a['price']}｜阈值{a['line']}｜{a['note']}")
    body = "\n".join(lines)
    body += "\n执行纪律：以收盘复核为准；当日新买T+1品种不能当日卖出。"
    targets = [("site", None)] + [(f"email:{ch.id}", ch) for ch in cfg.notification if ch.enabled]
    for key, channel in targets:
        if key in _buffer_delivery:
            continue
        try:
            if channel is None:
                notifications.add(title, body, [], kind="etf")
            else:
                results = notifier.broadcast([channel], title, body, [])
                if not results or not all(r.get("success") for r in results):
                    continue
            _buffer_delivery.add(key)
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 盘中预警推送失败: {exc}")
    if all(key in _buffer_delivery for key, _ in targets):
        del _alert_buffer[:len(_buffer_batch)]
        _buffer_batch.clear()
        _buffer_since = now_s if _alert_buffer else None
        _buffer_delivery.clear()


def push_notify_enabled(cfg: Any) -> bool:
    try:
        return bool(cfg.etf.enabled)
    except Exception:  # noqa: BLE001
        return True


# ----------------------------- 盘中冰点快报（14:40） -----------------------------

def freeze_intraday() -> dict[str, Any]:
    """盘中冰点快报：实时价近似 z20/5日涨幅，双确认即推送（收盘复核为准）。

    指标口径与收盘版一致，但均线/标准差锚定昨日收盘（不含今日盘中行）：
      z20 = (现价 - MA20昨锚) / SD20昨锚；r5 = 现价 / 5个交易日前收盘 - 1
    每日最多推送一次（claim_once 防重），通知+邮件双通道；状态提醒非买入信号。
    """
    cfg = load_config()
    ec = cfg.etf
    if not ec.enabled or not ec.freeze_intraday_enabled:
        return {"success": False, "error": "未启用", "hits": []}
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    spot = spot_map()  # 按码取数（腾讯优先），东财限流不再整段静默
    bars = _load_bars()
    hits: list[dict[str, Any]] = []
    for code, name in _pool_codes():
        df = bars.get(code)
        q = spot.get(code)
        if df is None or q is None or not q.get("price"):
            continue
        hist = df[df["date"].astype(str).str[:10] < today]  # 锚定昨日收盘
        if len(hist) < 25:
            continue
        c = hist["close"].astype(float)
        ma20, sd20 = float(c.rolling(20).mean().iloc[-1]), float(c.rolling(20).std(ddof=0).iloc[-1])
        if sd20 <= 0:
            continue
        live = float(q["price"])
        z20 = (live - ma20) / sd20
        r5 = (live / float(c.iloc[-5]) - 1) * 100 if len(c) >= 5 else 0.0
        if z20 <= float(ec.freeze_z) and r5 <= float(ec.freeze_r5):
            hits.append({"code": code, "name": name or q.get("name", code), "price": live,
                         "z20": round(z20, 2), "r5": round(r5, 2)})
    if not hits:
        return {"success": True, "date": today, "hits": [], "checked": True}
    title = f"【ETF 盘中冰点快报·14:40】{today} {len(hits)} 只触及冰点（收盘复核为准）"
    body = ""
    for h in hits:
        body += (f"\n- {h['name']}({h['code']}) 现价{h['price']}｜z20 {h['z20']:+.2f}≤{ec.freeze_z}｜"
                 f"盘中5日 {h['r5']:+.1f}%≤{ec.freeze_r5}%")
    body += ("\n\n⚠️ 冰点是状态提醒非买入信号（回测：冰点后 T+10 平均 -0.4~-0.6%）；"
             "收盘后以 15:20 扫描复核。")
    try:
        notifications.add(title, body, [], kind="etf")
        if cfg.notification:
            notifier.broadcast(cfg.notification, title, body, [])
    except Exception as exc:  # noqa: BLE001
        print(f"[etfwatch] 盘中冰点推送失败: {exc}")
    return {"success": True, "date": today, "hits": hits}


def etf_preconfirm(silent: bool = False) -> dict[str, Any]:
    """14:45 预确认提醒：收盘前 15 分钟预告「今晚将确认什么」，让次日执行有预案。

    - 未持仓且现价 ≥ 上轨 → 若收盘守住，今晚确认买入（明日执行）
    - 持仓且现价 < 中轨 → 若收盘不收回，今晚确认卖出
    - 临界（距线 ±0.5%）→ 标注关注
    claim_once 每日一次由调度器负责；silent=True 时只算不推（页面预览用）；
    走 spot_map（腾讯兜底），不依赖东财。
    """
    cfg = load_config()
    ec = cfg.etf
    if not ec.enabled:
        return {"success": False, "error": "未启用"}
    today_raw = str(ds.effective_trading_date()["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    spot = spot_map()
    if not spot:
        return {"success": False, "error": "行情源不可用", "items": []}
    bars = _load_bars()
    state = _load_state()
    held = _held_codes()
    buy, sell, near = [], [], []
    for code, name in _pool_codes():
        q = spot.get(code)
        df = bars.get(code)
        if not q or not q.get("price") or df is None:
            continue
        hist = df[df["date"].astype(str).str[:10] < today]
        if len(hist) < 20:
            continue
        c = hist["close"].astype(float)
        mid = float(c.rolling(20).mean().iloc[-1])
        up = float((c.rolling(20).mean() + ec.bb_std * c.rolling(20).std(ddof=0)).iloc[-1])
        live = float(q["price"])
        in_pos = code in held or bool((state.get(code) or {}).get("in_position"))
        if not in_pos and live >= up:
            buy.append((code, name or q.get("name", code), live, up))
        elif in_pos and live < mid:
            sell.append((code, name or q.get("name", code), live, mid))
        elif abs(live - mid) / mid <= 0.005 or abs(live - up) / up <= 0.005:
            near.append((code, name or q.get("name", code), live, mid, up))
    if not (buy or sell or near):
        return {"success": True, "date": today, "buy": [], "sell": [], "near": []}
    title = f"【ETF 预确认·14:45】买入候选 {len(buy)} / 卖出复核 {len(sell)} / 临界 {len(near)}"
    body = ""
    if buy:
        body += "\n若收盘守住上轨 → 今晚确认买入（明日执行）："
        body += "".join(f"\n- {n}({c}) 现{p:.3f} ≥ 上轨{u:.3f}" for c, n, p, u in buy)
    if sell:
        body += "\n若收盘不收回中轨 → 今晚确认卖出："
        body += "".join(f"\n- {n}({c}) 现{p:.3f} < 中轨{m:.3f}" for c, n, p, m in sell)
    if near:
        body += "\n临界观察（±0.5%）："
        body += "".join(f"\n- {n}({c}) 现{p:.3f}｜中轨{m:.3f}/上轨{u:.3f}" for c, n, p, m, u in near)
    body += "\n\n以 15:20 收盘复核为准；试错档日仓位按 1/4 执行。"
    if not silent:
        try:
            notifications.add(title, body, [], kind="etf")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, [])
        except Exception as exc:  # noqa: BLE001
            print(f"[etfwatch] 预确认推送失败: {exc}")
    return {"success": True, "date": today, "buy": buy, "sell": sell, "near": near}
