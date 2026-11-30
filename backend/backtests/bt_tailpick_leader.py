"""尾盘优选「龙头特征」回测（5 年日线，2021-01-04 ~ 2026-11-27）。

用户诉求：尾盘优选要优先推龙头股，不要杂毛。本脚本验证哪些「龙头特征」
在尾盘买入口径下真能提升次日期望，作为排序权重改动的依据。

特征（全部可从日线现算，14:35 线上可用）：
- zt5 / zt20：近 5 / 20 个交易日封板次数（涨停基因）
- lianban：截至昨日的连续封板天数（连板高度，今日未封=分歧日）
- mom20：近 20 日累计涨幅（人气/动量）
- amt 档：当日成交额 ≥10 亿 / ≥5 亿 / ≥2 亿（人气聚焦度）

口径与 bt_tailpick.py 一致：尾盘收盘价买入、未封板（close<high 且
涨幅未达阈值）、成交额≥2亿、非ST非北交所、板别缩放。

输出：bt5y/tailpick_leader_stats.json + 控制台分组对比。

用法: backend/.venv/bin/python backtests/bt_tailpick_leader.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[1]
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y"
OUT.mkdir(exist_ok=True, parents=True)

MIN_AMOUNT = 2e8
BUCKETS = [(0, 2), (2, 3), (3, 5), (5, 7), (7, 9.5)]


def is_20pct(code: str) -> bool:
    return code.startswith(("300", "301", "688", "689"))


def sealed_arr(c: np.ndarray, h: np.ndarray, pct: np.ndarray, code: str) -> np.ndarray:
    thr = 19.7 if is_20pct(code) else 9.7
    return (pct >= thr) & (c >= h - 1e-9)


def load_names() -> dict[str, str]:
    try:
        return json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def winsum(arr: np.ndarray, w: int) -> np.ndarray:
    """最近 w 天含当日的窗口和（起点不足时用可用天数）。"""
    cs = np.concatenate([[0.0], np.cumsum(arr.astype(float))])
    out = np.full(len(arr), np.nan)
    for t in range(len(arr)):
        lo = max(0, t - w + 1)
        out[t] = cs[t + 1] - cs[lo]
    return out


def main() -> None:
    t0 = time.time()
    names = load_names()
    files = sorted(KDIR.glob("*.csv"))
    print(f"股票数 {len(files)}")

    rows: list[dict] = []
    for fi, p in enumerate(files):
        code = p.stem
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name or code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "open", "close", "high", "amount", "pct_change"])
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 60:
            continue
        c = df["close"].astype(float).to_numpy()
        o = df["open"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        amt = df["amount"].astype(float).to_numpy()
        pct = df["pct_change"].astype(float).to_numpy() * 100
        n = len(df)
        scale = 2.0 if is_20pct(code) else 1.0
        se = sealed_arr(c, h, pct, code).astype(float)

        zt5 = winsum(se, 5)
        zt20 = winsum(se, 20)
        # 连板高度：截至 t-1 的连续封板天数（今日未封板时即「分歧日高度」）
        lian = np.zeros(n)
        for t in range(1, n):
            lian[t] = lian[t - 1] + 1 if se[t - 1] else 0
        with np.errstate(invalid="ignore", divide="ignore"):
            mom20 = np.full(n, np.nan)
            mom20[20:] = (c[20:] / c[:-20] - 1) * 100

        for t in range(21, n - 6):
            if amt[t] < MIN_AMOUNT or not np.isfinite(c[t]) or c[t] <= 0:
                continue
            thr = 19.7 if is_20pct(code) else 9.7
            if pct[t] >= thr or c[t] >= h[t] - 1e-9:   # 封板/近涨停买不进
                continue
            pv = pct[t] / scale
            lab = None
            for lo, hi in BUCKETS:
                if lo <= pv < hi:
                    lab = f"{lo:g}-{hi:g}%"
                    break
            if lab is None:
                continue
            r1o = (o[t + 1] / c[t] - 1) * 100 if o[t + 1] > 0 else np.nan
            r1c = (c[t + 1] / c[t] - 1) * 100
            r5c = (c[t + 5] / c[t] - 1) * 100
            a = amt[t]
            rows.append({
                "code": code, "date": df["date"].iloc[t], "bucket": lab,
                "pct": round(pct[t], 2),
                "zt5": int(zt5[t]), "zt20": int(zt20[t]),
                "lianban": int(lian[t]),
                "mom20": round(mom20[t], 2) if np.isfinite(mom20[t]) else None,
                "amt10": a >= 1e9, "amt5": a >= 5e8,
                "ret1_open": round(r1o, 3) if np.isfinite(r1o) else None,
                "ret1_close": round(r1c, 3), "ret5_close": round(r5c, 3),
            })
        if fi % 800 == 0:
            print(f"  ... {fi}/{len(files)} {time.time()-t0:.0f}s")

    all_df = pd.DataFrame(rows)
    all_df.to_csv(OUT / "tailpick_leader_raw.csv", index=False)
    print(f"样本 {len(all_df)} 条，耗时 {time.time()-t0:.0f}s")

    def st(sub: pd.DataFrame, col: str) -> dict:
        s = sub[col].dropna()
        return {"n": int(len(s)), "mean": round(float(s.mean()), 2),
                "median": round(float(s.median()), 2),
                "win": round(float((s > 0).mean() * 100), 2)} if len(s) else {}

    def grp(name, sub):
        return {"name": name, "ret1_open": st(sub, "ret1_open"),
                "ret1_close": st(sub, "ret1_close"), "ret5_close": st(sub, "ret5_close")}

    groups = [
        grp("全部（对照）", all_df),
        grp("5日内有涨停（zt5≥1）", all_df[all_df["zt5"] >= 1]),
        grp("5日内≥2板（zt5≥2）", all_df[all_df["zt5"] >= 2]),
        grp("20日内≥2板（zt20≥2）", all_df[all_df["zt20"] >= 2]),
        grp("20日内≥3板（zt20≥3）", all_df[all_df["zt20"] >= 3]),
        grp("昨日连板≥2（分歧日）", all_df[all_df["lianban"] >= 2]),
        grp("昨日连板≥3（分歧日）", all_df[all_df["lianban"] >= 3]),
        grp("成交额≥10亿", all_df[all_df["amt10"]]),
        grp("成交额≥5亿", all_df[all_df["amt5"]]),
        grp("龙头基因（zt5≥1 & ≥5亿）", all_df[(all_df["zt5"] >= 1) & all_df["amt5"]]),
        grp("强龙头（zt20≥2 & ≥10亿）", all_df[(all_df["zt20"] >= 2) & all_df["amt10"]]),
        grp("杂毛（zt20=0 & <5亿）", all_df[(all_df["zt20"] == 0) & ~all_df["amt5"]]),
        grp("杂毛+低动量（zt20=0 & mom20<5%）", all_df[(all_df["zt20"] == 0) & (all_df["mom20"].fillna(0) < 5)]),
    ]
    # 按涨幅段拆分：低涨幅段（0-5%）与强涨幅段（5-9.5%）
    lo = all_df[all_df["bucket"].isin(["0-2%", "2-3%", "3-5%"])]
    hi = all_df[all_df["bucket"].isin(["5-7%", "7-9.5%"])]
    split = []
    for tag, base in [("低涨幅0-5%", lo), ("强涨幅5-9.5%", hi)]:
        split.append(grp(f"{tag}·全部", base))
        split.append(grp(f"{tag}·龙头基因 zt5≥1", base[base["zt5"] >= 1]))
        split.append(grp(f"{tag}·强龙头 zt20≥2&≥10亿", base[(base["zt20"] >= 2) & base["amt10"]]))
        split.append(grp(f"{tag}·杂毛 zt20=0&<5亿", base[(base["zt20"] == 0) & ~base["amt5"]]))

    stats = {"groups": groups, "split": split,
             "generated": time.strftime("%Y-%m-%d %H:%M"), "n_total": len(all_df)}
    (OUT / "tailpick_leader_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n===== 全样本龙头特征分组 =====")
    print(f"{'分组':<26}{'N':>8}{'T+1开盘中位':>10}{'胜率':>7}{'T+1均':>8}{'T+5中位':>9}{'T+5胜率':>8}")
    for g in groups:
        r1, r5 = g["ret1_open"], g["ret5_close"]
        print(f"{g['name']:<26}{r1.get('n', 0):>8}"
              f"{r1.get('median', 0):>10.2f}{r1.get('win', 0):>7.2f}"
              f"{r1.get('mean', 0):>8.2f}"
              f"{r5.get('median', 0):>9.2f}{r5.get('win', 0):>8.2f}")
    print("\n===== 按涨幅段拆分 =====")
    for g in split:
        r1, r5 = g["ret1_open"], g["ret5_close"]
        print(f"{g['name']:<26}{r1.get('n', 0):>8}"
              f"{r1.get('median', 0):>10.2f}{r1.get('win', 0):>7.2f}"
              f"{r1.get('mean', 0):>8.2f}"
              f"{r5.get('median', 0):>9.2f}{r5.get('win', 0):>8.2f}")


if __name__ == "__main__":
    sys.exit(main())
