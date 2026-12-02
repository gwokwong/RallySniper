"""口诀批量回测：MA5 五句纪律 + 十种 K 线形态的新形态（未与已证伪族重复的部分）。

口径（K线缓存 5191 只 × ~330 日，前复权日线）：
MA5 纪律：
  R3 远5日线卖一半：乖离 bias=(close/ma5-1) 分桶 ≤2 / 2~5 / 5~10 / >10 → 前向 T+1/5/10
  R4+R5 破MA5三日清仓：连续3日收盘<MA5（首日=跌破事件）→ 前向（教学=减半/清仓的依据）
新形态（低位=pos60≤0.4，60日区间口径；每个形态同时报 低位/全体）：
  K3 布林破底：收盘 < 布林下轨(20,2)
  K5 底部放量阴突破：10日内巨量阴线（量≥2×vma5、阴线）位于低位，今日收盘突破该阴线最高价
  K6 身怀多线：低位阳包阴（今日阳线实体包覆昨日实体且放量）
  K7 三外有三：连续3板后≤5日回调不破二板收盘，今日再度涨停 → 前向
  K8 巨阳入海：连跌≥5日累计≤-12% 后，今日低开高走天量阳（量≥2.5×vma5、涨≥5%）
  K9 九阳上阵：20日累计≤-12% 后连续9根小阳（0<pct<5）
  K10 连阴递量反包：连续≥4阴且量逐日递增，今日阳线收盘反包（> 前两日最高价）
教学已测过/同族不再测：口诀2长下影（P1已证伪）、回踩MA5（龙空龙已证伪）、
口诀10反包（洗盘反包强势版已验证冠军）、破MA5减半（5/10日线噪音结论已有）。
"""
import sys, json
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")
from typing import Any

import numpy as np
import pandas as pd

from app import replay as rp

ARCHIVE = "/Users/xxwei/myspace/gupiao/backend/backtests/moujue_k_result.json"
TH = lambda code: 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8

bars = rp._load_bars()


def fwd(c, i, k):
    return (c[i + k] / c[i] - 1) * 100 if i + k < len(c) else np.nan


buckets = {"R3": [], "R5": [], "K3": [], "K5": [], "K6": [], "K7": [], "K8": [], "K9": [], "K10": []}
n_stock = 0
for code, df in bars.items():
    if code.startswith(("4", "8", "92")) or len(df) < 110:
        continue
    n_stock += 1
    o = df["open"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    p = df["pct_change"].to_numpy(dtype=float)
    dtl = [str(x)[:10] for x in df["date"]]
    n = len(c)
    th = TH(code)
    ma5 = pd.Series(c).rolling(5).mean().to_numpy()
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    mid = pd.Series(c).rolling(20).mean().to_numpy()
    sd = pd.Series(c).rolling(20).std(ddof=0).to_numpy()
    vma5 = pd.Series(v).rolling(5).mean().shift(1).to_numpy()
    hi60 = pd.Series(h).rolling(60).max().to_numpy()
    lo60 = pd.Series(l).rolling(60).min().to_numpy()
    pos60 = (c - lo60) / np.maximum(hi60 - lo60, 1e-9)
    sealed = (p >= th) & (c >= h * 0.995)
    yang_body = np.maximum(o, c) - np.minimum(o, c)
    for i in range(65, n - 11):
        bias = (c[i] / ma5[i] - 1) * 100 if np.isfinite(ma5[i]) and ma5[i] > 0 else np.nan
        base = {"code": code, "date": dtl[i], "pos": float(pos60[i]),
                "t1": fwd(c, i, 1), "t5": fwd(c, i, 5), "t10": fwd(c, i, 10)}
        # R3 乖离分桶（每根bar都记）
        if np.isfinite(bias):
            rows = buckets["R3"]
            rows.append({**base, "bias": round(bias, 2)})
        # R5 破MA5第三日
        below3 = all(c[i - k] < ma5[i - k] for k in (0, 1, 2)) if all(np.isfinite(ma5[i - k]) for k in (0, 1, 2)) else False
        if below3 and not (i >= 3 and all(c[i - k] < ma5[i - k] for k in (1, 2, 3))):
            buckets["R5"].append({**base})
        # K3 布林破底
        if np.isfinite(sd[i]) and sd[i] > 0 and c[i] < mid[i] - 2 * sd[i]:
            buckets["K3"].append({**base})
        # K5 底部放量阴突破（10日内巨量阴、今日破其高）
        win = slice(max(0, i - 10), i)
        big_yin = [j for j in range(win.start, win.stop)
                   if v[j] >= 2 * max(vma5[j], 1) and c[j] < o[j] and pos60[j] <= 0.4]
        if big_yin and c[i] > h[max(big_yin)] and sealed[i]:
            rows_k5 = buckets["K5"]
            rows_k5.append({**base, "low": bool(pos60[i] <= 0.4)})
        # K6 身怀多线（阳包阴，低位）
        if (c[i] > o[i] and c[i - 1] < o[i - 1]
                and c[i] >= o[i - 1] and o[i] <= c[i - 1]
                and yang_body[i] >= yang_body[i - 1] and v[i] >= vma5[i] and pos60[i] <= 0.4):
            buckets["K6"].append({**base})
        # K7 三外有三
        run_end = -1
        for j in range(i, max(0, i - 6), -1):
            if sealed[j]:
                run_end = j
            else:
                break
        if 0 <= run_end - 2 and all(sealed[run_end - 2:run_end + 1]):
            b2_close = c[run_end - 1]  # 二板收盘
            pull_ok = all(c[k] >= b2_close for k in range(run_end + 1, i))  # 回调不破二板收盘
            if pull_ok and c[i - 1] < c[i] and sealed[i]:
                buckets["K7"].append({**base, "low": bool(pos60[i] <= 0.4)})
        # K8 巨阳入海
        if i >= 6:
            down5 = all(p[i - k] < 0 for k in range(1, 6))
            cum = (c[i - 5] / c[i - 6] - 1) * 100 if c[i - 6] > 0 else 0
            if down5 and cum <= -12 and c[i] > o[i] and p[i] >= 5 \
                    and v[i] >= 2.5 * max(vma5[i], 1) and o[i] < c[i - 1]:
                buckets["K8"].append({**base})
        # K9 九阳上阵（第9根小阳当日）
        if i >= 9:
            nine = all(0 < p[i - k] < 5 for k in range(0, 9))
            cum20 = (c[i] / c[i - 20] - 1) * 100 if c[i - 20] > 0 else 0
            if nine and cum20 <= -12 + 9 * 2:  # 深跌+九小阳整体涨幅不大
                buckets["K9"].append({**base})
        # K10 连阴递量反包
        if i >= 4:
            yins = [k for k in range(i - 4, i) if c[k] < o[k]]
            if len(yins) == 4 and c[i] > o[i]:
                v_inc = all(v[yins[k] + 1] > v[yins[k]] for k in range(3))
                fanbao = c[i] > max(h[i - 2], h[i - 1])
                if v_inc and fanbao and pos60[i] <= 0.4:
                    buckets["K10"].append({**base})

# ===== 输出 =====
print(f"个股 {n_stock} 只扫描完成\n")
print("===== R3 MA5 乖离分桶（'远离5日线先卖一半'检验）=====")
d3 = pd.DataFrame(buckets["R3"]).dropna(subset=["t5", "t10"])
for b, lab in zip([(-99, 2), (2, 5), (5, 10), (10, 999)], ["乖离≤2%", "2~5%", "5~10%（卖一半区）", ">10%"]):
    g = d3[d3["bias"].between(*b)]
    if len(g) < 20:
        print(f"  {lab}: 样本不足({len(g)})"); continue
    print(f"  {lab:<12}{len(g):>6}件 T+1 {g['t1'].mean():+.2f}% | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== R5 破MA5三日（'减半/清仓'依据：前向应为负）=====")
g = pd.DataFrame(buckets["R5"]).dropna(subset=["t5", "t10"])
if len(g) >= 10:
    print(f"  {len(g)}件: T+1 {g['t1'].mean():+.2f}% | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== 新形态（低位 vs 全体）=====")
for k in ("K3", "K5", "K6", "K7", "K8", "K9", "K10"):
    if not buckets[k]:
        print(f"  {k}: 样本不足(0)"); continue
    d = pd.DataFrame(buckets[k])
    if "t5" not in d.columns:
        print(f"  {k}: 样本不足(0)"); continue
    d = d.dropna(subset=["t5", "t10"])
    if len(d) == 0:
        print(f"  {k}: 样本不足(0)"); continue
    if "low" in d.columns:
        for lab, g in (("低位", d[d["low"]]), ("全体", d)):
            if len(g) < 10:
                print(f"  {k}·{lab}: 样本不足({len(g)})"); continue
            print(f"  {k}·{lab}: {len(g)}件 T+1 {g['t1'].mean():+.2f}%/{(g['t1']>0).mean()*100:.0f}%"
                  f" | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
                  f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
    else:
        print(f"  {k}: {len(d)}件 T+1 {d['t1'].mean():+.2f}% | T+5 {d['t5'].mean():+.2f}%"
              f"/{(d['t5']>0).mean()*100:.0f}% | T+10 {d['t10'].mean():+.2f}%")
json.dump({k: len(v) for k, v in buckets.items()},
          open("/Users/xxwei/myspace/gupiao/backend/backtests/moujue_k_result.json", "w", encoding="utf-8"),
          ensure_ascii=False)
print("\n归档: backtests/moujue_k_result.json")
