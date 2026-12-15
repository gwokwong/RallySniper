"""盘中实时异动提醒（intraday_wzq 口径）× 大盘 gate 的历史回测。

用户问题：「大盘行情比较好的时候，盘中实时异动提醒我买入，历史上是好还是坏？」

代理规则（日线近似 intraday_wzq 的 waiting→weak→reclaimed→confirmed 链）：
- D-1 炸板：盘中触及涨停（high≥昨收×(1+th)）但收盘未封住（pct<th）
- D 日：先弱（low<昨收）→ 收复（close>昨收）→ 放量（vol≥1.5×前5日均量）
  → 突破（close>D-1 最高价）→ 触发买入，触发价 ≈ D-1 最高价（盘中上穿位）
- 大盘 gate（日级，盘前已知，无前视）：强市日 = 涨停家数≥100 或 点火溢价>0；
  弱市日 = 涨停<100 且 溢价≤0
- 前向：T+1 收盘 / T+5 收盘，均相对触发价；另测「收盘站稳触发价」子组

已知局限（如实）：日线无法还原分钟级确认时点与滑点，触发价用 D-1 高点近似；
真实系统有 45 秒确认与最高接受价上限，实盘滑点会比回测略差。

用法: backend/.venv/bin/python backtests/bt_wzq_gate.py
输出: backend/backtests/bt5y/wzq_gate_stats.json + 控制台表格
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[1]
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y" / "wzq_gate_stats.json"
OUT.parent.mkdir(exist_ok=True, parents=True)


def day_meta(bars: dict[str, pd.DataFrame]) -> dict[str, dict]:
    """全市场日级 meta：nzt（涨停家数）、premium（昨封板股今日中位涨幅）。"""
    nzt: dict[str, int] = {}
    prem: dict[str, list] = {}
    th_map = lambda c: 19.5 if c.startswith(("688", "689", "300", "301")) else 9.8
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")) or len(df) < 5:
            continue
        p = df["pct_change"].to_numpy(dtype=float)
        c = df["close"].to_numpy(dtype=float)
        h = df["high"].to_numpy(dtype=float)
        th = th_map(code)
        pc = np.empty(len(p)); pc[0] = np.nan; pc[1:] = c[:-1]
        sealed = (p >= th) & (c >= h * 0.995)
        dates = [str(x)[:10] for x in df["date"]]
        for i in range(1, len(p)):
            if not np.isfinite(p[i]):
                continue
            d = dates[i]
            if sealed[i]:
                nzt[d] = nzt.get(d, 0) + 1
            if sealed[i - 1] and np.isfinite(p[i]):
                prem.setdefault(d, []).append(float(p[i]))
    return {d: {"nzt": nzt.get(d, 0),
                "premium": float(np.median(v)) if (v := prem.get(d)) else None}
            for d in set(nzt) | set(prem)}


def detect(df: pd.DataFrame, code: str) -> list[dict]:
    """intraday_wzq 日线代理事件。"""
    c = df["close"].astype(float).to_numpy()
    h = df["high"].astype(float).to_numpy()
    l = df["low"].astype(float).to_numpy()
    p = df["pct_change"].astype(float).to_numpy()
    v = df["volume"].astype(float).to_numpy()
    dates = [str(x)[:10] for x in df["date"]]
    n = len(c)
    if n < 30:
        return []
    th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
    v5 = pd.Series(v).rolling(5).mean().to_numpy()
    rows = []
    for i in range(6, n - 5):
        if not all(np.isfinite(x) for x in (p[i], p[i - 1], c[i - 2], c[i - 1], h[i - 1])):
            continue
        pc1 = c[i - 2]                       # D-1 的昨收
        bomb1 = h[i - 1] >= pc1 * (1 + th / 100) and p[i - 1] < th   # D-1 炸板
        if not bomb1:
            continue
        weak = l[i] < c[i - 1]               # 先弱
        reclaimed = c[i] > c[i - 1]          # 收复
        volok = v[i] >= 1.5 * max(v5[i - 1], 1)
        breakout = c[i] > h[i - 1]           # 收盘价上穿 D-1 高点（日线口径：盘中必曾上穿）
        if not (weak and reclaimed and volok and breakout):
            continue
        trig = h[i - 1]                      # 触发价 ≈ 上穿 D-1 高点
        rows.append({
            "date": dates[i], "year": dates[i][:4],
            "t1": (c[i + 1] / trig - 1) * 100,
            "t5": (c[i + 5] / trig - 1) * 100,
            "close_gain": (c[i] / trig - 1) * 100,  # 当日收盘脱离触发价幅度
        })
    return rows


def agg(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    t1 = np.array([r["t1"] for r in rows])
    t5 = np.array([r["t5"] for r in rows])
    return {"n": len(rows),
            "t1": round(float(t1.mean()), 2), "t1_win": round(float((t1 > 0).mean() * 100), 1),
            "t5": round(float(t5.mean()), 2), "t5_win": round(float((t5 > 0).mean() * 100), 1)}


if __name__ == "__main__":
    # 直接本地加载缓存目录（不经 replay 内存层）
    files = sorted(KDIR.glob("*.csv"))
    bars = {}
    for f in files:
        code = f.stem
        if code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(f)
            if len(df) >= 30:
                bars[code] = df
        except Exception:  # noqa: BLE001
            continue
    meta = day_meta(bars)
    events = []
    for code, df in bars.items():
        for r in detect(df, code):
            m = meta.get(r["date"])
            if not m:
                continue
            r["gate"] = "strong" if (m["nzt"] >= 100 or (m["premium"] is not None and m["premium"] > 0)) else "weak"
            r["code"] = code
            events.append(r)

    result = {
        "all": agg(events),
        "strong": agg([r for r in events if r["gate"] == "strong"]),
        "weak": agg([r for r in events if r["gate"] == "weak"]),
        # 收盘勉强站上触发价（<1%）vs 大幅脱离（≥3%）——突破质量分层
        "strong_grind": agg([r for r in events if r["gate"] == "strong" and r["close_gain"] < 1.0]),
        "strong_extend": agg([r for r in events if r["gate"] == "strong" and r["close_gain"] >= 3.0]),
    }
    by_year = {}
    for y in sorted({r["year"] for r in events if r["gate"] == "strong"}):
        by_year[y] = agg([r for r in events if r["gate"] == "strong" and r["year"] == y])
    result["strong_by_year"] = by_year
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"盘中异动×大盘gate 回测：{len(bars)} 只 | 输出 {OUT}")
    for k in ("all", "strong", "weak", "strong_grind", "strong_extend"):
        r = result[k]
        if r["n"]:
            print(f"{k:<13} N={r['n']:>6}  T+1 {r['t1']:+.2f}%/{r['t1_win']}%  T+5 {r['t5']:+.2f}%/{r['t5_win']}%")
    print("强市日分年：")
    for y, r in by_year.items():
        if r["n"]:
            print(f"  {y}: N={r['n']} T+1 {r['t1']:+.2f}%/{r['t1_win']}% T+5 {r['t5']:+.2f}%/{r['t5_win']}%")
