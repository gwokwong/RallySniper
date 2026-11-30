"""个股主力资金画像（东财数据中心真实大单口径 + 主力成本线）。

与 ETF 资金层（etfwatch.fund_profile）同源不同物：
  · ETF 用新浪四档口径，靠申赎套利机制形成折溢价 → 看「抢筹/出货」
  · 个股用东财 RPT_DMSK_TS_STOCKNEW，多了 **主力 20/60 日成本价** → 可看「浮盈派发 / 被套护盘」

为什么主力成本重要：同样净流入 1 亿，主力浮盈 15% 时是"加仓推升"，
浮亏 8% 时是"护盘接盘"，含义完全相反。只看净额分不出来。

=====================================================================
定位声明（必须保留，避免被当成择时策略用）
=====================================================================
本模块**没有回测，也无法回测**：东财这份报表只提供当日快照，历史主力成本/分档净额
拿不到（akshare 的东财历史资金流同样走 push2，本机不通）。所以它的定位是
**盘中/盘后资金观察**，用来回答"这波是谁在买、主力是赚着走还是套着扛"，
不产生买卖点。可回测的择时仍然只有 S4（收盘突破）与 L1（两级追入）。
=====================================================================

四象限判定的依据（2026-11-30 实测样本，非统计结论）：
    688981 中芯国际  现价 135.68 / 主力20日成本 117.33（+15.6% 浮盈），当日净流出 2.82 亿 → 获利派发
    300750 宁德时代  现价 218.80 / 主力20日成本 235.09（−6.9% 浮亏），当日净流入 0.71 亿 → 护盘吸筹
同一资金流方向，因为主力成本位置不同，结论相反——这正是本模块的价值。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import datasource as ds

# 主力浮盈/浮亏阈值（%）：±5% 以内视为成本附近，不做方向判断
_COST_EDGE = 5.0


def _quadrant(cost20_gap: float | None, prime_net: float, prime_ratio: float | None) -> tuple[str, str, list[str]]:
    """（主力成本位置 × 当日资金方向）→ (象限, 建议, 标签列表)。

    prime_ratio 为 None 时（成交额缺失）仍按净额绝对值兜底：|净额| ≥ 0.5 亿才算有效方向。
    """
    tags: list[str] = []
    strong_enough = (prime_ratio is not None and abs(prime_ratio) >= 1.0) or (
        prime_ratio is None and abs(prime_net) >= 5e7)
    if cost20_gap is None:
        if prime_net > 0 and strong_enough:
            tags.append("主力净流入（无成本数据）")
            return ("—", "hold", tags)
        return ("—", "hold", tags)
    if cost20_gap >= _COST_EDGE:
        # 主力在成本之上：流出=兑现，流入=加仓
        if prime_net < 0 and strong_enough:
            tags.append(f"主力浮盈{cost20_gap:+.1f}%仍在流出")
            return ("获利派发", "sell_watch", tags)
        if prime_net > 0 and strong_enough:
            tags.append(f"浮盈{cost20_gap:+.1f}%继续加仓")
            return ("加仓推升", "hold", tags)
        tags.append(f"主力浮盈{cost20_gap:+.1f}%")
        return ("高位整理", "hold", tags)
    if cost20_gap <= -_COST_EDGE:
        # 主力在成本之下：流入=护盘/吸筹，流出=割肉
        if prime_net > 0 and strong_enough:
            tags.append(f"主力被套{cost20_gap:+.1f}%仍买")
            return ("护盘吸筹", "buy_watch", tags)
        if prime_net < 0 and strong_enough:
            tags.append(f"主力被套{cost20_gap:+.1f}%继续撤")
            return ("割肉出逃", "sell_watch", tags)
        tags.append(f"主力浮亏{cost20_gap:+.1f}%")
        return ("低位僵持", "hold", tags)
    # 成本附近
    if prime_net > 0 and strong_enough:
        tags.append("成本附近获资金承接")
        return ("成本承接", "hold", tags)
    if prime_net < 0 and strong_enough:
        tags.append("成本附近资金撤离")
        return ("成本失守", "sell_watch", tags)
    return ("成本附近", "hold", tags)


def _today_str() -> str:
    """当前交易日（YYYY-MM-DD）。"""
    try:
        raw = str(ds.effective_trading_date().get("date") or "")
    except Exception:  # noqa: BLE001
        return ""
    return raw if "-" in raw else f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"


def _f(value: Any) -> float | None:
    """任意来源数值 → 有限浮点；不能转就 None（脏值只丢该维度，不让整表 500）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if (f != f or f in (float("inf"), float("-inf"))) else f


def profile(code: str, flow: dict[str, Any] | None = None,
            quote: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """单只个股的资金画像。flow/quote 可由调用方批量预取后传入。"""
    fl = flow if flow is not None else (ds.stock_flow_map([code]).get(code) or {})
    if not fl or not isinstance(fl, dict):
        return None
    qt = quote if quote is not None else (ds.spot_quote_map([code]).get(code) or {})
    prime = _f(fl.get("prime_net")) or 0.0
    amt = _f(qt.get("amount")) or 0.0
    prime_ratio = round(prime / amt * 100, 2) if amt > 0 else None
    quadrant, action, tags = _quadrant(_f(fl.get("cost20_gap")), prime, prime_ratio)
    # 数据新鲜度：东财报表盘前只更新到前一交易日。把昨日资金当成今天的买卖依据
    # 是这类"资金提醒"最容易犯的错，因此显式标记，前端据此降级展示。
    d = str(fl.get("date") or "")
    today = _today_str()
    stale = bool(d and today and d != today)
    if stale:
        tags = [f"资金数据为 {d}（非当日）"] + list(tags)
    c20, c60 = _f(fl.get("cost20")), _f(fl.get("cost60"))
    return {
        "code": fl.get("code") or code,
        "name": fl.get("name") or qt.get("name") or fl.get("code") or code,
        "close": (_f(fl.get("close")) if _f(fl.get("close")) is not None
                  else _f(qt.get("price"))),
        "pct": (_f(fl.get("pct")) if _f(fl.get("pct")) is not None
                else _f(qt.get("change_pct"))),
        "amount_yi": round(amt / 1e8, 2) if amt else None,
        "prime_net_yi": round(prime / 1e8, 2),
        "prime_ratio": prime_ratio,
        "super_net_yi": round((_f(fl.get("super_net")) or 0.0) / 1e8, 2),
        "big_net_yi": round((_f(fl.get("big_net")) or 0.0) / 1e8, 2),
        "cost20": round(c20, 4) if c20 else None,
        "cost60": round(c60, 4) if c60 else None,
        "cost20_gap": round((_f(fl.get("cost20_gap")) or 0.0), 2)
        if _f(fl.get("cost20_gap")) is not None else None,
        "cost60_gap": round((_f(fl.get("cost60_gap")) or 0.0), 2)
        if _f(fl.get("cost60_gap")) is not None else None,
        "org_part": (round((_f(fl.get("org_part")) or 0.0) * 100, 1)
                     if _f(fl.get("org_part")) is not None else None),
        # 东财 TOTALSCORE 是长浮点（80.61523668），不 round 会顶破表格列宽
        "score": (round(_f(fl.get("score")), 1) if _f(fl.get("score")) is not None else None),
        "rank": _f(fl.get("rank")),
        "date": d or None, "stale": stale,
        "quadrant": quadrant, "action": action, "tags": tags,
        "source": fl.get("source"),
    }


def scan(scope: str = "pool", top: int = 30) -> dict[str, Any]:
    """个股资金扫描。

    scope:
      pool     —— 标的池
      holdings —— 当前持仓（这两个都走 filter 精确查，1 次请求）
      global   —— 全市场主力净流入榜（分页 11 次约 3 秒，120 秒缓存）
      codes    —— 由调用方传入代码（见 scan_codes）
    """
    if scope == "global":
        flows = ds.stock_flow_map()          # 全市场，1 次分页（约 3 秒，120 秒缓存）
        if not flows:
            return {"scope": "global", "n": 0, "items": [],
                    "time": datetime.now().isoformat(timespec="seconds")}
        # 只对候选取行情：全市场 5000+ 只逐个取行情会拼出超长 URL / 触发降级链，
        # 曾是本接口卡死 2 分钟以上的根因（东财 push2 限流）。资金榜排序只依赖净额，
        # 行情（成交额）只用于算净占比，因此按净额先截断再补行情即可。
        ranked = sorted(((c, v) for c, v in flows.items() if isinstance(v, dict)),
                        key=lambda kv: -(_f(kv[1].get("prime_net")) or 0.0))
        cand = ranked[:max(80, min(len(ranked), top * 4))]
        quotes = ds.spot_quote_map([c for c, _ in cand])
        rows = []
        for code, fl in cand:
            p = profile(code, flow=fl, quote=quotes.get(code) or {})
            if p:
                rows.append(p)
        rows.sort(key=lambda r: -(r["prime_net_yi"] or 0))
        return {"scope": "global", "n": len(flows), "items": rows[:top],
                "time": datetime.now().isoformat(timespec="seconds")}

    codes = _pool_codes() if scope == "pool" else _holdings_codes()
    return scan_codes(codes, scope=scope)


def scan_codes(codes: list[str] | set[str] | None, scope: str = "codes") -> dict[str, Any]:
    """按给定代码批量出资金画像（1 次东财 filter + 1 次腾讯行情）。"""
    # 统一清洗：'sh600000' / '600000.SH' / None 都要能落到 6 位数字代码，
    # 否则会拼出接口查不到的假代码并静默消失。
    # 同时保序去重：'sh600000,600000.SH,600000.0' 归一后是同一只，
    # 不去重会在信号表里重复出现多行。
    want = list(dict.fromkeys(c for c in (ds.norm_code(x) for x in (codes or [])) if c))
    if not want:
        return {"scope": scope, "n": 0, "items": [],
                "time": datetime.now().isoformat(timespec="seconds")}
    flows = ds.stock_flow_map(want)
    quotes = ds.spot_quote_map(want)
    items = []
    for code in want:
        p = profile(code, flow=flows.get(code) or {}, quote=quotes.get(code) or {})
        if p:
            items.append(p)
    items.sort(key=lambda r: -(r["prime_net_yi"] or 0))
    return {"scope": scope, "n": len(items), "items": items,
            "time": datetime.now().isoformat(timespec="seconds")}


def _pool_codes() -> list[str]:
    """标的池代码（cfg.watchlist，不含 ETF——ETF 走 etfwatch 的新浪四档口径）。"""
    try:
        from .config import load_config
        return [c for c in (ds.norm_code(x) for x in (load_config().watchlist or [])) if c]
    except Exception:  # noqa: BLE001
        return []


def _holdings_codes() -> list[str]:
    try:
        from .config import load_config
        return [c for c in (ds.norm_code(x) for x in (load_config().holdings or [])) if c]
    except Exception:  # noqa: BLE001
        return []
