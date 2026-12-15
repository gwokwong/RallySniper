"""首板接力回测：超跌首板 / 趋势首板，D1 放量 ≥1.2x，D2 仍在 5 日线上买入。

规则（用户口径 2026-12-16）：
  D0 首板：涨停且近 20 日无涨停；必须是「换手板」——排除一字板（全天最低价≈涨停价）
          与天量板（成交量创 60 日新高）；分两类——
            X 超跌反弹首板：D0 前 20 日跌幅 ≤-15%；
            T 趋势首板：MA5>MA10>MA20 多头且 20 日涨幅 5%~35%、无涨停。
  D1 放量：成交量 ≥ D0 的 1.2 倍；
  D2 买入：收盘（14:50 口径）仍在 5 日线上方 → 买入。D2 封板（尾盘买不进）单独标注。

卖出对比（核心问题：60分钟K线破5日线好不好）：
  Exit-H「60分钟破5日线代理」：盘中 low < MA5 即视为 60 分钟级破位 → 以 min(开盘, MA5) 成交。
        （5 年缓存无 60 分钟线；60 分钟收盘破 60分钟MA5 大体等价于「日内价格跌破日 MA5」）
  Exit-C「日线收盘口径」：收盘 < MA5 才卖，以收盘价成交。
  两者 T+1 约束一致（买入日不可卖），最长持有 20 日收盘强制了结。

口径：日线代理、含同窗口上证对齐残差（防牛市贝塔）。数据 data/kline_cache_5y。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
KDIR = HERE.parent / "data" / "kline_cache_5y"
OUT = HERE / "bt5y" / "firstboard_stats.json"
IDX = HERE / "bt5y" / "index_sh000001.json"

TH = lambda code: 19.5 if code.startswith(("300", "301", "688", "689")) else 9.7

MAX_HOLD = 20          # 最长持有交易日
DROP_TH = -15.0        # 超跌阈值：前20日跌幅
VOL_MULT = 1.2         # D1 放量倍数
TREND_LO, TREND_HI = 5.0, 35.0   # 趋势首板 20 日涨幅带


def load_index() -> dict[str, float]:
    raw = json.loads(IDX.read_text())
    if isinstance(raw, dict):
        return {str(k)[:10]: float(v["close"] if isinstance(v, dict) else v)
                for k, v in raw.items()}
    return {}


def exit_scan(j0: int, c: np.ndarray, o: np.ndarray, l: np.ndarray,
              ma5: np.ndarray, mode: str) -> tuple[int, float, str] | None:
    """从 j0（T+1 起第一个可卖日）扫描卖出。返回 (卖出日, 价格, 原因)。"""
    n = len(c)
    for j in range(j0, min(j0 + MAX_HOLD, n)):
        if mode == "hourly":
            if l[j] < ma5[j] and np.isfinite(ma5[j]):
                px = min(o[j], ma5[j])       # 低开直接开盘卖，否则按破位瞬间≈MA5 成交
                return j, float(px), "破5日线"
        else:  # close
            if c[j] < ma5[j] and np.isfinite(ma5[j]):
                return j, float(c[j]), "收盘破5日线"
    j = min(j0 + MAX_HOLD - 1, n - 1)
    return j, float(c[j]), "持有20日了结"


def detect(df: pd.DataFrame, code: str) -> list[dict]:
    out: list[dict] = []
    c = df["close"].astype(float).to_numpy()
    o = df["open"].astype(float).to_numpy()
    h = df["high"].astype(float).to_numpy()
    l = df["low"].astype(float).to_numpy()
    p = df["pct_change"].astype(float).to_numpy()
    v = df["volume"].astype(float).to_numpy()
    tvr = df["turnover"].astype(float).to_numpy()
    dates = [str(x)[:10] for x in df["date"]]
    n = len(c)
    if n < 90:
        return out
    thr = TH(code)
    ma5 = pd.Series(c).rolling(5).mean().to_numpy()
    ma10 = pd.Series(c).rolling(10).mean().to_numpy()
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    v20 = pd.Series(v).rolling(20).mean().to_numpy()
    hh60v = pd.Series(v).rolling(60).max().to_numpy()

    for i in range(65, n - MAX_HOLD - 3):
        if not (p[i] >= thr and np.isfinite(p[i])):      # 涨停
            continue
        if (p[max(0, i - 20):i] >= thr).any():           # 近20日无涨停=首板
            continue
        # ---- 换手板过滤：排除一字/T字 与 天量 ----
        if l[i] / c[i - 1] - 1 >= thr / 100 * 0.995:     # 最低价≈涨停价 → 一字/T字
            continue
        if np.isfinite(hh60v[i]) and v[i] >= hh60v[i] * 0.999:  # 成交量创60日新高=天量
            continue
        if not (np.isfinite(v20[i]) and v20[i] > 0 and v[i] <= v20[i - 1] * 3.0):
            continue                                     # 异常爆量（>前20日均量3x）兜底排除
        r20 = (c[i] / c[i - 20] - 1) * 100
        # ---- 分类 ----
        kind = None
        if r20 <= DROP_TH:
            kind = "X超跌"
        elif (np.isfinite(ma20[i]) and ma5[i] > ma10[i] > ma20[i]
              and TREND_LO <= r20 <= TREND_HI):
            kind = "T趋势"
        else:
            continue
        # ---- D1 放量 ≥1.2x ----
        if i + 2 >= n or not np.isfinite(v[i + 1]) or v[i] <= 0:
            continue
        if v[i + 1] < VOL_MULT * v[i]:
            continue
        # ---- D2 仍在5日线上 → 买入（尾盘口径）----
        if not np.isfinite(ma5[i + 2]):
            continue
        entry_px = float(c[i + 2])
        if entry_px <= ma5[i + 2]:
            continue
        sealed = p[i + 2] >= thr if np.isfinite(p[i + 2]) else False  # D2封板尾盘买不进
        rec = {
            "code": code, "date": dates[i], "kind": kind,
            "entry": entry_px, "entry_date": dates[i + 2],
            "sealed": bool(sealed), "tvr": float(tvr[i]) if np.isfinite(tvr[i]) else None,
            "r20": round(r20, 1),
        }
        # 卖出对比：hourly（60分钟代理） vs close（日线收盘）
        for mode, tag in (("hourly", "H"), ("close", "C")):
            ex = exit_scan(i + 3, c, o, l, ma5, mode)
            if ex:
                jj, px, why = ex
                rec[f"ret_{tag}"] = round((px / entry_px - 1) * 100, 2)
                rec[f"hold_{tag}"] = jj - (i + 2)
                rec[f"why_{tag}"] = why
        out.append(rec)
    return out


def agg(rows: list[dict], tag: str) -> dict:
    s = [r[f"ret_{tag}"] for r in rows if r.get(f"ret_{tag}") is not None]
    hd = [r[f"hold_{tag}"] for r in rows if r.get(f"hold_{tag}") is not None]
    if not s:
        return {"n": 0}
    a = np.array(s)
    return {
        "n": len(s),
        "avg": round(float(a.mean()), 2),
        "median": round(float(np.median(a)), 2),
        "win": round(float((a > 0).mean() * 100), 1),
        "worst": round(float(a.min()), 1),
        "best": round(float(a.max()), 1),
        "hold_avg": round(float(np.mean(hd)), 1) if hd else None,
    }


def neutralize(rows: list[dict], idx: dict[str, float], tag: str) -> list[dict]:
    days = sorted(idx)
    arr = np.array([idx[d] for d in days])
    pos = {d: i for i, d in enumerate(days)}
    out = []
    for r in rows:
        i = pos.get(r["entry_date"])
        if i is None or r.get(f"ret_{tag}") is None:
            continue
        hj = r[f"hold_{tag}"]
        j = min(i + hj, len(days) - 1)
        if j <= i:
            continue
        r2 = dict(r)
        r2[f"ret_{tag}"] = round(r[f"ret_{tag}"] - (arr[j] / arr[i] - 1) * 100, 2)
        out.append(r2)
    return out


def show(title: str, rows: list[dict], idx: dict[str, float]) -> None:
    print(f"\n== {title} ==")
    for tag, name in (("H", "Exit-H 60分钟破5日线代理"), ("C", "Exit-C 日线收盘破5日线")):
        a = agg(rows, tag)
        neu = agg(neutralize(rows, idx, tag), tag)
        print(f"  [{tag}] {name}")
        print(f"      raw: n={a['n']} avg={a['avg']}% 中位={a['median']}% 胜率={a['win']}% "
              f"均持={a['hold_avg']}天 最差={a['worst']}% 最好={a['best']}%")
        if neu["n"]:
            print(f"      中性: avg={neu['avg']}% 胜率={neu['win']}% (n={neu['n']})")
    # 分年份（H 口径）
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["date"][:4], []).append(r)
    for y in sorted(by):
        a = agg(by[y], "H")
        c = agg(by[y], "C")
        if a["n"]:
            print(f"    {y}: H avg={a['avg']}% win={a['win']}% | C avg={c['avg']}% win={c['win']}% (n={a['n']})")
    # 换手率分层（H 口径）
    tiers = [("换手<5%", 0, 5), ("5-10%", 5, 10), ("10-15%", 10, 15), (">15%", 15, 1e9)]
    print("  换手率分层(H口径):", end="")
    for name, lo, hi in tiers:
        sub = [r for r in rows if r.get("tvr") is not None and lo <= r["tvr"] < hi]
        a = agg(sub, "H")
        if a["n"]:
            print(f"  {name}: avg={a['avg']}% win={a['win']}% n={a['n']}", end="")
    print()
    # D2 封板子集（执行风险）
    sealed = [r for r in rows if r["sealed"]]
    if sealed:
        a = agg(sealed, "H")
        print(f"  D2封板(尾盘买不进)子集: n={a['n']} avg={a['avg']}% win={a['win']}%")


def main() -> None:
    idx = load_index()
    buckets: dict[str, list[dict]] = {"X超跌": [], "T趋势": []}
    files = sorted(KDIR.glob("*.csv"))
    print(f"首板接力回测：{len(files)} 只，{files[0].stem}~{files[-1].stem}", flush=True)
    funnel = {"board": 0, "not_in_oneline": 0, "kind": 0, "d1": 0, "d2": 0}
    for f in files:
        code = f.stem
        try:
            df = pd.read_csv(f)
        except Exception:
            continue
        if len(df) < 90:
            continue
        rows = detect(df, code)
        for r in rows:
            buckets[r["kind"]].append(r)
            funnel["d2"] += 1

    result = {k: [r for r in v] for k, v in buckets.items()}
    OUT.write_text(json.dumps(result, ensure_ascii=False))

    print(f"\n共入池事件: 超跌 {len(buckets['X超跌'])} / 趋势 {len(buckets['T趋势'])}")
    for kind, rows in buckets.items():
        show(kind, rows, idx)

    # H vs C 差异解剖：H 更早止损省了多少 / 多吃了多少震荡
    both = [r for r in buckets["X超跌"] + buckets["T趋势"]
            if r.get("ret_H") is not None and r.get("ret_C") is not None]
    if both:
        dh = np.array([r["ret_H"] for r in both])
        dc = np.array([r["ret_C"] for r in both])
        diff = dh - dc
        print(f"\n== H vs C 逐笔差异 (n={len(both)}) ==")
        print(f"  H 平均比 C {'多赚' if diff.mean() > 0 else '少赚'} {abs(diff.mean()):.2f}%/笔")
        print(f"  H 更优占比 {float((diff > 0).mean()) * 100:.1f}% | C 更优 {float((diff < 0).mean()) * 100:.1f}% | 相同 {float((diff == 0).mean()) * 100:.1f}%")
        big = [(r["code"], r["date"], r["ret_H"], r["ret_C"]) for r in both
               if abs(r["ret_H"] - r["ret_C"]) > 10]
        print(f"  |差异|>10% 的笔数: {len(big)}；示例(前10): {big[:10]}")
        print(f"  H 均持 {np.mean([r['hold_H'] for r in both]):.1f} 天 vs C 均持 {np.mean([r['hold_C'] for r in both]):.1f} 天")


if __name__ == "__main__":
    main()
