"""12-15 涨停票盘中可捕获性回测：水下/0轴埋伏窗口统计（2026-12-16）。

用户命题：上海贝岭 12-15 涨停，能否不等涨停、而在盘中「水下或 0 轴附近」
用量比/换手/成交量提前提示买入？

方法：12-15 涨停池 40 只 × sina 5 分钟分时（09:35~15:00），
统计每只票的关键时点涨幅（开盘 / 10:00 / 10:30 / 首封时刻）与早盘量能
（10:00 前累计量 ÷ 前一日全天量 ≈ 类量比），回答——
  1) 涨停票中有多大比例在 10:00 / 10:30 时点仍处于水下或 0~2%（可埋伏窗口）；
  2) 埋伏时点的量能特征（类量比阈值）；
  3) 从埋伏价到收盘的当日捕获收益。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import akshare as ak
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import datasource as ds  # noqa: E402

OUT = Path(__file__).resolve().parent / "bt5y" / "underwater_1215.json"
DATE = "2026-12-15"


def bar_time(ts: str) -> str:
    return str(ts)[11:16]


def load_day(df: pd.DataFrame, date: str) -> pd.DataFrame:
    d = df[df["day"].astype(str).str.startswith(date)].copy()
    d["t"] = d["day"].astype(str).str.slice(11, 16)
    return d.sort_values("t").reset_index(drop=True)


def analyze(code: str, name: str, first_seal: str) -> dict | None:
    sym = ("sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")) + code
    try:
        raw = ak.stock_zh_a_hist_min_sina(symbol=sym, period="5")
        raw["volume"] = raw["volume"].astype(float)
    except Exception:
        return None
    day = load_day(raw, DATE)
    if len(day) < 20:
        return None
    # 前一日全天量（类量比分母）
    dates = raw["day"].astype(str).str[:10]
    prev_days = sorted(set(dates) - {DATE})
    if not prev_days:
        return None
    prev_day = raw[dates == prev_days[-1]]
    prev_vol = float(prev_day["volume"].sum())
    pre_close = None
    # sina 分时无昨收字段，用前一日最后一根 close 近似（收盘价）
    if len(prev_day):
        pre_close = float(prev_day.iloc[-1]["close"])
    if not pre_close or pre_close <= 0:
        return None

    o = day.iloc[0]["open"]
    open_pct = (float(o) / pre_close - 1) * 100
    row = {"code": code, "name": name, "first_seal": first_seal,
           "open_pct": round(open_pct, 2), "pre_close": pre_close}
    for t, key in (("10:00", "p1000"), ("10:30", "p1030"), ("14:00", "p1400")):
        sub = day[day["t"] <= t]
        if len(sub):
            row[key] = round((float(sub.iloc[-1]["close"]) / pre_close - 1) * 100, 2)
        else:
            row[key] = None
    # 10:00 前累计量 ÷ 前一日全天量
    early = day[day["t"] <= "10:00"]
    row["vol_ratio_1000"] = round(float(early["volume"].sum()) / prev_vol, 2) if prev_vol > 0 else None
    # 早盘最低点（首封前）与低点时点
    seal_t = f"{first_seal[:2]}:{first_seal[2:4]}" if len(first_seal) == 6 else None
    pre_seal = day[day["t"] <= seal_t] if seal_t else day
    if len(pre_seal):
        lo_i = pre_seal["low"].astype(float).idxmin()
        row["low_pct"] = round((float(pre_seal.loc[lo_i, "low"]) / pre_close - 1) * 100, 2)
        row["low_time"] = bar_time(pre_seal.loc[lo_i, "day"])
    # 10:00 时点买入的当日收益（以 10:00 收盘价近似，买不进涨停再标注）
    if row.get("p1000") is not None:
        close = float(day.iloc[-1]["close"])
        buy = float(day[day["t"] <= "10:00"].iloc[-1]["close"])
        row["ret_1000_to_close"] = round((close / buy - 1) * 100, 2)
        row["buyable_1000"] = buy < close * 0.999  # 非已封死
    return row


def main() -> None:
    pool = ds.limit_up_pool_detail("20261215", ttl=300)
    rows = []
    for r in pool:
        rec = analyze(r["code"], r.get("name") or "", r.get("first_seal") or "")
        if rec:
            rows.append(rec)
        time.sleep(0.35)
    print(f"完成 {len(rows)}/{len(pool)} 只")
    OUT.write_text(json.dumps(rows, ensure_ascii=False))

    df = pd.DataFrame(rows)
    print(f"\n=== 12-15 涨停票（{len(df)} 只）盘中可捕获性 ===")
    for key, label in (("open_pct", "开盘"), ("p1000", "10:00"), ("p1030", "10:30")):
        s = df[key].dropna()
        print(f"{label}: 水下(<0) {(s < 0).mean() * 100:.0f}% | 0~2% {((s >= 0) & (s < 2)).mean() * 100:.0f}% "
              f"| 2~5% {((s >= 2) & (s < 5)).mean() * 100:.0f}% | ≥5% {(s >= 5).mean() * 100:.0f}% "
              f"| 中位 {s.median():+.1f}%")
    vr = df["vol_ratio_1000"].dropna()
    print(f"10:00 前量/昨日全天量: 中位 {vr.median():.2f} | ≥0.5 {(vr >= 0.5).mean() * 100:.0f}% | ≥0.35 {(vr >= 0.35).mean() * 100:.0f}%")
    ret = df["ret_1000_to_close"].dropna()
    buyable = df[df["buyable_1000"] == True]  # noqa: E712
    print(f"10:00 时点可买(未封死): {len(buyable)}/{len(df)} 只，当日捕获收益 中位 {ret.median():+.1f}% 均值 {ret.mean():+.1f}%")
    lo = df.dropna(subset=["low_pct"])
    print(f"首封前早盘最低: 水下 {(lo['low_pct'] < 0).mean() * 100:.0f}% | 0~2% {((lo['low_pct'] >= 0) & (lo['low_pct'] < 2)).mean() * 100:.0f}%")
    # 贝岭
    bl = df[df["code"] == "600171"]
    if len(bl):
        print("\n贝岭 600171:", bl.iloc[0].to_dict())


if __name__ == "__main__":
    main()
