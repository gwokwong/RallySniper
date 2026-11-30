"""尾盘优选买入规则回测（5 年日线，2021-01-04 ~ 2026-11-27）。

用户诉求：尾盘（≈14:40 收盘价买入）从全市场优选最多 4 只，
价格最好 ≤50 元，验证「涨幅 3-5%」档是否优于其他档位，
且必须可买进（未封涨停）。

口径：
- 买入 = 信号日收盘价（尾盘 14:40 价以收盘近似）；
- 未封板判定：close < 当日 high（尾盘仍在交易）且 pct 未达涨停阈值
  （主板 9.7%、创业/科创 19.7% 双阈值）；
- 涨幅分桶按板别缩放：主板 20% 板按两倍计（5-10% 相当于主板 2.5-5%）；
- 流动性：成交额 ≥ 2 亿；
- ST 按当前名称过滤（历史曾戴帽无法回溯，结论注明此局限）；
- 卖出口径：T+1 开盘 / T+1 收盘 / T+5 收盘 三档。

输出：bt5y/tailpick_bins.csv + tailpick_stats.json + 控制台摘要。

用法: backend/.venv/bin/python backtests/bt_tailpick.py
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

MIN_AMOUNT = 2e8          # 成交额下限（元）
MAX_PRICE = 50.0          # 价格软上限
# 主板涨幅桶（%）；20% 板（30/68 开头）全部 ×2
BUCKETS = [(0, 2), (2, 3), (3, 5), (5, 7), (7, 9.5), (9.5, 11), (11, 101)]


def bucket_label(lo: float, hi: float) -> str:
    if hi >= 101:
        return "涨停/近涨停"
    return f"{lo:g}-{hi:g}%"


def is_20pct(code: str) -> bool:
    return code.startswith(("300", "301", "688", "689"))


def sealed(close: float, high: float, pct: float, code: str) -> bool:
    """收盘封板：收盘=最高 且 涨幅达阈值（近似，未考虑集合竞价撮合价精度）。"""
    thr = 19.7 if is_20pct(code) else 9.7
    return bool(close >= high - 1e-9 and pct >= thr)


def load_names() -> dict[str, str]:
    try:
        return json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def main() -> None:
    t0 = time.time()
    names = load_names()
    files = sorted(KDIR.glob("*.csv"))
    print(f"股票数 {len(files)}")

    rows: list[dict] = []          # 每次入选（code, date, bucket, price, ret…）
    for fi, p in enumerate(files):
        code = p.stem
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name or code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "open", "close", "high", "volume", "amount", "pct_change"])
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 40:
            continue
        c = df["close"].astype(float).to_numpy()
        o = df["open"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        v = df["volume"].astype(float).to_numpy()
        amt = df["amount"].astype(float).to_numpy()
        pct = df["pct_change"].astype(float).to_numpy() * 100  # 引擎里可能是小数
        n = len(df)
        scale = 2.0 if is_20pct(code) else 1.0
        with np.errstate(invalid="ignore", divide="ignore"):
            ma20 = pd.Series(c).rolling(20).mean().to_numpy()
            ma20_prev = np.roll(ma20, 5)   # 5 日前的 MA20（斜率）
            vol5 = pd.Series(v).rolling(5).mean().to_numpy()
            hh20 = pd.Series(h).rolling(20).max().to_numpy()  # 20 日高点
        ma20_prev[:5] = np.nan
        vol_ratio = v / vol5 if vol5 is not None else None

        for t in range(n - 6):
            if amt[t] < MIN_AMOUNT or not np.isfinite(c[t]) or c[t] <= 0:
                continue
            # 尾盘买入口径：未封死（收盘仍在成交）且未达涨停阈值
            if sealed(c[t], h[t], pct[t], code):
                lab = "涨停/近涨停"
            else:
                pv = pct[t] / scale
                lab = None
                for lo, hi in BUCKETS[:-1]:
                    if lo <= pv < hi:
                        lab = bucket_label(lo, hi)
                        break
                if lab is None:
                    continue
            r1o = (o[t + 1] / c[t] - 1) * 100 if o[t + 1] > 0 else np.nan
            r1c = (c[t + 1] / c[t] - 1) * 100
            r5c = (c[t + 5] / c[t] - 1) * 100
            # 因子（供条件分组）：趋势 / 量能 / 接近20日高点
            above_ma20 = bool(np.isfinite(ma20[t]) and c[t] > ma20[t])
            ma20_up = bool(np.isfinite(ma20[t]) and np.isfinite(ma20_prev[t]) and ma20[t] > ma20_prev[t])
            vr = float(v[t] / vol5[t]) if np.isfinite(vol5[t]) and vol5[t] > 0 else np.nan
            near_high = float(c[t] / hh20[t] - 1) if np.isfinite(hh20[t]) and hh20[t] > 0 else np.nan
            rows.append({
                "code": code, "date": df["date"].iloc[t],
                "bucket": lab, "price": c[t],
                "pct": round(pct[t], 2),
                "cheap": bool(c[t] <= MAX_PRICE),
                "above_ma20": above_ma20, "ma20_up": ma20_up,
                "vr": round(vr, 3) if np.isfinite(vr) else None,
                "near_high": round(near_high * 100, 2) if np.isfinite(near_high) else None,
                "ret1_open": round(r1o, 3) if np.isfinite(r1o) else None,
                "ret1_close": round(r1c, 3), "ret5_close": round(r5c, 3),
            })
        if fi % 800 == 0:
            print(f"  ... {fi}/{len(files)} {time.time()-t0:.0f}s")

    all_df = pd.DataFrame(rows)
    all_df.to_csv(OUT / "tailpick_raw.csv", index=False)
    print(f"入选样本 {len(all_df)} 条，耗时 {time.time()-t0:.0f}s")

    def summarize(sub: pd.DataFrame) -> dict:
        if sub.empty:
            return {}
        def st(col: str) -> dict:
            s = sub[col].dropna()
            return {"n": int(len(s)), "mean": round(float(s.mean()), 2),
                    "median": round(float(s.median()), 2),
                    "win": round(float((s > 0).mean() * 100), 1),
                    "p10": round(float(s.quantile(0.10)), 2),
                    "p90": round(float(s.quantile(0.90)), 2)} if len(s) else {}
        return {"ret1_open": st("ret1_open"), "ret1_close": st("ret1_close"),
                "ret5_close": st("ret5_close")}

    # 1) 档位对比（全价格域）
    bins = []
    for lab, sub in all_df.groupby("bucket"):
        bins.append({"bucket": lab, **summarize(sub)})
    # 2) 档位 × 价格（≤50 vs >50）
    bins_price = []
    for (lab, cheap), sub in all_df.groupby(["bucket", "cheap"]):
        bins_price.append({"bucket": lab, "price": "≤50" if cheap else ">50",
                           **summarize(sub)})
    # 3) 3-5% 档按年份
    yr = []
    sub35 = all_df[all_df["bucket"] == "3-5%"]
    sub35 = sub35.copy()
    sub35["year"] = sub35["date"].str[:4]
    for y, s in sub35.groupby("year"):
        yr.append({"year": y, **summarize(s)})

    # 4) 条件组合：在负期望的裸档位上加过滤，找正期望子集
    def grp(name, sub):
        return {"name": name, **summarize(sub)}

    conds = []
    b35 = all_df[all_df["bucket"] == "3-5%"]
    b25 = all_df[all_df["bucket"].isin(["2-3%", "3-5%"])]
    for name, sub in [
        ("3-5% 裸档（对照）", b35),
        ("3-5% & 站上MA20", b35[b35["above_ma20"]]),
        ("3-5% & MA20向上", b35[b35["ma20_up"]]),
        ("3-5% & MA20向上&站上", b35[b35["ma20_up"] & b35["above_ma20"]]),
        ("3-5% & 量比≥1.5", b35[b35["vr"].fillna(0) >= 1.5]),
        ("3-5% & 趋势&量比≥1.5", b35[b35["ma20_up"] & b35["above_ma20"] & (b35["vr"].fillna(0) >= 1.5)]),
        ("2-5% & 趋势&量比≥1.5", b25[b25["ma20_up"] & b25["above_ma20"] & (b25["vr"].fillna(0) >= 1.5)]),
        ("2-5% & 趋势&量比≥1.5&≤50元", b25[b25["ma20_up"] & b25["above_ma20"] & (b25["vr"].fillna(0) >= 1.5) & b25["cheap"]]),
        ("2-5% & 趋势&量比&距20日高<5%", b25[b25["ma20_up"] & b25["above_ma20"] & (b25["vr"].fillna(0) >= 1.5) & (b25["near_high"].fillna(-99) > -5)]),
        ("2-9.5% & 趋势&量比≥1.5", all_df[all_df["bucket"].isin(["2-3%", "3-5%", "5-7%", "7-9.5%"]) & all_df["ma20_up"] & all_df["above_ma20"] & (all_df["vr"].fillna(0) >= 1.5)]),
    ]:
        conds.append(grp(name, sub))

    stats = {"buckets": bins, "buckets_by_price": bins_price, "bucket_3_5_by_year": yr,
             "conditional": conds,
             "generated": time.strftime("%Y-%m-%d %H:%M"), "n_total": len(all_df)}
    (OUT / "tailpick_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    pd.DataFrame(bins).to_csv(OUT / "tailpick_bins.csv", index=False)

    print("\n===== 档位对比（全价格域，尾盘收盘买入）=====")
    print(f"{'档位':<12}{'N':>9}{'T+1开盘':>16}{'T+1收盘':>16}{'T+5收盘':>16}")
    for b in bins:
        r1, r1c, r5 = b.get("ret1_open", {}), b.get("ret1_close", {}), b.get("ret5_close", {})
        print(f"{b['bucket']:<12}{r1.get('n', 0):>9}"
              f"{r1.get('median', 0):>8.2f}%/{r1.get('win', 0):>4.1f}%"
              f"{r1c.get('median', 0):>8.2f}%/{r1c.get('win', 0):>4.1f}%"
              f"{r5.get('median', 0):>8.2f}%/{r5.get('win', 0):>4.1f}%")
    print("\n===== 档位 × 价格 =====")
    print(f"{'档位':<10}{'价格':>6}{'N':>9}{'T+1开盘':>16}{'T+5收盘':>16}")
    for b in bins_price:
        r1, r5 = b.get("ret1_open", {}), b.get("ret5_close", {})
        print(f"{b['bucket']:<10}{b['price']:>6}{r1.get('n', 0):>9}"
              f"{r1.get('median', 0):>8.2f}%/{r1.get('win', 0):>4.1f}%"
              f"{r5.get('median', 0):>8.2f}%/{r5.get('win', 0):>4.1f}%")
    print("\n===== 3-5% 档分年份 =====")
    for y in yr:
        r1 = y.get("ret1_open", {})
        print(f"{y['year']}: N={r1.get('n')} T+1开盘 中位 {r1.get('median')}% 胜率 {r1.get('win')}%")

    print("\n===== 条件组合（找正期望子集）=====")
    print(f"{'组合':<28}{'N':>8}{'T+1开盘中位':>10}{'胜率':>7}{'T+1开盘均':>10}{'T+5中位':>9}{'T+5胜率':>8}")
    for g in conds:
        r1o, r5 = g.get("ret1_open", {}), g.get("ret5_close", {})
        r1c = g.get("ret1_close", {})
        print(f"{g['name']:<28}{r1o.get('n', 0):>8}"
              f"{r1o.get('median', 0):>10.2f}{r1o.get('win', 0):>7.1f}"
              f"{r1o.get('mean', 0):>10.2f}"
              f"{r5.get('median', 0):>9.2f}{r5.get('win', 0):>8.1f}")


if __name__ == "__main__":
    main()
