"""板块过热检验：科创/半导体单日暴涨之后，5 日内怎么走。

用 688（科创板）与 300（创业板）全体个股的当日涨跌幅中位数构造等权"板块温度"，
筛选「板块中位涨幅 >= 阈值」的日子，看后续 1/3/5 日板块中位累计与全市场中位，
以及次日"高开后回落"的比例。回答"科创半导体今天涨 8 个点，后面怎么办"。

输出 backend/backtests/bt5y/hotboard.json
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
BT = BASE / "backtests" / "bt5y"

m = pd.read_csv(BT / "market_daily.csv")
for k in (1, 2, 3, 5, 10):
    m[f"kcb_f{k}"] = m["kcb_med"].shift(-k)
    m[f"cyb_f{k}"] = m["cyb_med"].shift(-k)
    m[f"idx_f{k}"] = (m["idx_close"].shift(-k) / m["idx_close"] - 1) * 100
    m[f"market_f{k}"] = m["med_pct"].shift(-k)
# 板块 3 日累计中位（近似：逐日中位相加，不做复利，量级足够）
m["kcb_cum3"] = m["kcb_f1"] + m["kcb_f2"] + m["kcb_f3"]
m["kcb_cum5"] = m["kcb_cum3"] + m["kcb_med"].shift(-4) + m["kcb_med"].shift(-5)
m["market_cum3"] = m["market_f1"] + m["market_f2"] + m["market_f3"]

h = m[(m["date"] >= "2021-12-01") & m["kcb_cum3"].notna()].copy()


def blk(d: pd.DataFrame) -> dict:
    if d.empty:
        return {}
    return {
        "n": int(len(d)),
        "kcb_f1": round(float(d["kcb_f1"].mean()), 2),
        "kcb_cum3": round(float(d["kcb_cum3"].mean()), 2),
        "kcb_cum5": round(float(d["kcb_cum5"].mean()), 2),
        "kcb_win3": round(float((d["kcb_cum3"] > 0).mean() * 100), 1),
        "idx_f5": round(float(d["idx_f5"].mean()), 2),
        "market_cum3": round(float(d["market_cum3"].mean()), 2),
        "dates": d["date"].tolist()[-8:],
    }


out: dict = {}
print("科创板中位涨幅分档 → 后续板块中位累计")
for lo, hi, lab in [(2, 4, "2~4%"), (4, 6, "4~6%"), (6, 8, "6~8%"), (8, 99, ">8%")]:
    d = h[(h["kcb_med"] >= lo) & (h["kcb_med"] < hi)]
    b = blk(d)
    out[lab] = b
    if b:
        print(f"  {lab:6s} n={b['n']:3d} 次日 {b['kcb_f1']}% 3日累计 {b['kcb_cum3']}% "
              f"(胜率 {b['kcb_win3']}%) 5日累计 {b['kcb_cum5']}% | 全市场中位3日 {b['market_cum3']}% "
              f"| 上证5日 {b['idx_f5']}%")

# 连续两日科创板强势（今天 + 上周五）
h["kcb_prev"] = h["kcb_med"].shift(1)
d2 = h[(h["kcb_med"] >= 3) & (h["kcb_prev"] >= 5)]
b2 = blk(d2)
out["连续两日科创强"] = b2
if b2:
    print(f"\n连两日科创强(前日>=5%,今日>=3%) n={b2['n']} 次日 {b2['kcb_f1']}% "
          f"3日累计 {b2['kcb_cum3']}% 5日 {b2['kcb_cum5']}% 上证5日 {b2['idx_f5']}%")
    print("  最近样本:", b2["dates"])

# 创业板同样口径
for lo, hi, lab in [(4, 6, "创4~6%"), (6, 99, "创>6%")]:
    d = h[(h["cyb_med"] >= lo) & (h["cyb_med"] < hi)]
    if d.empty:
        continue
    print(f"  {lab:8s} n={len(d):3d} 次日 {d['cyb_f1'].mean():.2f}% "
          f"3日 {(d['cyb_f1'] + d['cyb_f2'] + d['cyb_f3']).mean():.2f}%")

(BT / "hotboard.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print("\n写入 hotboard.json")
