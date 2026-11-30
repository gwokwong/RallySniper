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
   非ST非北交所），按信号强度+量能排序，最多 4 只；
2. 技术补位：不足 4 只时从全市场快照按「3-5%+≤50元+量比」补，
   明确标注「技术补位·裸档负期望」；
3. ETF 建议：可买入（中轨上、资金分≥60、未追高）/ 抄底（下轨区、
   资金分≥55）/ 持仓复核（跌破中轨）。

数据源全部复用现有模块：tdxwatch.latest_signals（15:14 已算好全市场）、
ds.spot_quote_map（腾讯批量按码，含量比/换手）、ds.stock_spot（全市场快照，
东财不通时新浪兜底）、etfwatch.status/fund_scan。发送后落盘
data/tailpick_<date>.json 供接口与前端展示。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from . import datasource as ds
from . import notifications, notifier
from .config import load_config

STATE_DIR = Path(__file__).resolve().parents[1] / "data"

MIN_AMOUNT = 2e8          # 流动性下限（成交额，元）
PRICE_SOFT_MAX = 50.0     # 价格软上限（超出降权，不硬剔除）
# 可买入涨幅上限：主板涨停 10%、20cm 板等效按主板口径（用户约束"涨太多不买"，
# 20cm 板涨 12-15% 与主板涨停同等风险）。涨停附近（>9.5%）一律不买。
PCT_BUY_MAX = 9.5
TECH_PCT_LO, TECH_PCT_HI = 3.0, 5.0   # 技术补位档（回测最优非涨停档）
TAILPICK_N = 4

SIGNAL_PRIORITY = {"鬼手买进A": 100, "鬼手抄底": 92, "鬼手买进B": 85}
SIGNAL_LABEL = {"鬼手买进A": "买进A", "鬼手抄底": "抄底", "鬼手买进B": "买进B"}


def _f(v: Any) -> float | None:
    try:
        f = float(v)
        return None if f != f else f  # NaN 过滤
    except (TypeError, ValueError):
        return None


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


def strategy_candidates() -> list[dict[str, Any]]:
    """策略池：昨日 tdx 全市场信号 + 当日实时约束过滤。"""
    from . import tdxwatch
    try:
        sig_all = tdxwatch.latest_signals()
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] tdx 信号不可用: {exc}")
        sig_all = {}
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

    quotes = ds.spot_quote_map(list(cand)) or {}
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
        if _sealed(q, code):
            continue
        if amt < MIN_AMOUNT:
            continue
        out.append({
            "code": code, "name": name, "price": price, "pct": round(pct, 2),
            "amount_yi": round(amt / 1e8, 2),
            "vr": _f(q.get("volume_ratio")), "turnover": _f(q.get("turnover")),
            "signal": sig["label"], "days_ago": sig["days_ago"], "sig_score": sig["score"],
            "pool": "strategy", "price_pen": max(0.0, price / PRICE_SOFT_MAX - 1),
        })
    # 信号分为主、量比/换手为辅、价格>50 降权
    out.sort(key=lambda x: (x["sig_score"]
                            + min(x["vr"] or 1.0, 3.0) * 4
                            + (x["turnover"] or 0) * 0.5
                            - x["price_pen"] * 12),
             reverse=True)
    return out


def technical_candidates(exclude: set[str], limit: int = 24) -> list[dict[str, Any]]:
    """技术补位池：裸 3-5% 档（回测最优非涨停档），必须标注负期望。"""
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
        if not (TECH_PCT_LO <= pct < TECH_PCT_HI):   # 严格 3-5% 档（回测最优非涨停档）
            continue
        if amt < MIN_AMOUNT:
            continue
        high = _f(row.get(col["high"])) if col["high"] else None
        if high and price >= high - 1e-6 and pct >= 9.7:
            continue  # 封板
        out.append({
            "code": code, "name": name, "price": price, "pct": round(pct, 2),
            "amount_yi": round(amt / 1e8, 2),
            "vr": _f(row.get(col["vr"])) if col["vr"] else None,
            "turnover": _f(row.get(col["turnover"])) if col["turnover"] else None,
            "signal": "技术补位", "days_ago": 0, "sig_score": 0,
            "pool": "technical",
            "price_pen": max(0.0, price / PRICE_SOFT_MAX - 1),
        })
    out.sort(key=lambda x: ((min(x["vr"] or 1.0, 3.0)) * 4 + (x["turnover"] or 0) * 0.5
                            - x["price_pen"] * 12), reverse=True)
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
        live = _f(f.get("price")) or _f(p.get("price"))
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


def compose(label: str) -> dict[str, Any] | None:
    """合成推荐结果（不推送）。返回 None 表示无可发内容。"""
    today = ds.effective_trading_date()["date"]
    today = today if "-" in today else f"{today[:4]}-{today[4:6]}-{today[6:8]}"
    strat = strategy_candidates()
    picked = strat[:TAILPICK_N]
    tech_note = ""
    if len(picked) < TAILPICK_N:
        tech = technical_candidates(exclude={x["code"] for x in picked})
        need = TAILPICK_N - len(picked)
        picked += tech[:need]
        if tech[:need]:
            tech_note = f"\n（其中 {need} 只为技术补位：裸 3-5% 档无策略命中，回测 T+1 中位 -0.09%，仅作观察）"
    if not picked:
        return None
    etf = etf_advice()
    return {"date": today, "label": label, "stocks": picked,
            "tech_note": tech_note, "etf": etf}


def push(label: str = "尾盘") -> dict[str, Any]:
    """计算 + 推送 + 落盘。"""
    cfg = load_config()
    r = compose(label)
    if not r:
        return {"success": False, "reason": "无候选"}
    stocks, etf = r["stocks"], r["etf"]
    title = f"【{label}优选 {r['date']}】个股 {len(stocks)} 只 / ETF 买 {len(etf['buy'])} 抄底 {len(etf['dip'])}"
    body = f"\n【个股优选（最多 {TAILPICK_N} 只）】{r['tech_note']}"
    for s in stocks:
        pool_tag = "" if s["pool"] == "strategy" else "·技术补位"
        body += (f"\n- {s['name']}({s['code']}) 现价 {s['price']}（{s['pct']:+.2f}%）"
                 f"｜信号 {s['signal']}"
                 + (f"·{s['days_ago']}日前" if s.get("days_ago") else "")
                 + f"｜成交额 {s['amount_yi']}亿"
                 + (f"｜量比 {s['vr']:.1f}" if s.get("vr") else "")
                 + pool_tag)
    body += "\n\n回测警示：裸涨幅档尾盘买入为负期望，以上以策略命中为主；信号收盘确认、次日执行。"

    if etf["buy"]:
        body += "\n\n【ETF·可买入】"
        body += "".join(f"\n- {x['name']}({x['code']}) {x['price']:.3f}"
                        f"｜资金分 {x['score']:g}"
                        + (f"｜主力净流入 {x['net_in_yi']:.1f}亿" if x.get("net_in_yi") is not None else "")
                        + f"｜{x['note']}" for x in etf["buy"])
    if etf["dip"]:
        body += "\n\n【ETF·抄底观察（分批，勿一次打满）】"
        body += "".join(f"\n- {x['name']}({x['code']}) {x['price']:.3f}（{x['pct']:+.2f}%）｜{x['note']}"
                        for x in etf["dip"])
    if etf["review"]:
        body += "\n\n【持仓 ETF 复核】"
        body += "".join(f"\n- {x['name']}({x['code']}) {x['price']:.3f}｜{x['note']}"
                        for x in etf["review"])
    if not (etf["buy"] or etf["dip"] or etf["review"]):
        body += "\n\n【ETF】池内暂无可买入/抄底建议。"
    body += "\n\n尾盘买入≈收盘价成交；试错日仓位按 1/4 执行；不构成投资建议。"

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
               "pushed_at": datetime.now().isoformat(timespec="seconds")}
        tmp = STATE_DIR / f"tailpick_{r['date']}.json.tmp"
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATE_DIR / f"tailpick_{r['date']}.json")
    except Exception as exc:  # noqa: BLE001
        print(f"[tailpick] 落盘失败: {exc}")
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
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
