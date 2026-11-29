"""三点战法·个股全市场回测（与 ETF 版同口径，枢轴预计算提速）。
样本：kline_cache 全部个股（330日）。检验四区分层 + 突破趋势线/跌破反转线事件。
"""
import sys, json
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")
from typing import Any
import numpy as np
import pandas as pd
from app import replay as rp

K, WIN = 3, 60
ARCHIVE = "/Users/xxwei/myspace/gupiao/backend/backtests/three_lines_stocks_result.json"


def pivots_of(arr: np.ndarray, kind: str) -> list[int]:
    out = []
    n = len(arr)
    for j in range(K, n - K):
        seg = arr[j - K:j + K + 1]
        if kind == "high" and arr[j] >= seg.max() and (seg == arr[j]).sum() == 1:
            out.append(j)
        if kind == "low" and arr[j] <= seg.min() and (seg == arr[j]).sum() == 1:
            out.append(j)
    return out


def lines_at(h, l, ph, pl, i, lo):
    cands_h = [j for j in ph if j + K <= i and j >= lo]
    if len(cands_h) < 2:
        return None
    a, b = cands_h[-2], cands_h[-1]
    if not (h[b] < h[a] and b - a >= 5):
        return None
    slope = (h[b] - h[a]) / (b - a)
    c_cands = [j for j in pl if j + K <= i and j >= b]
    if not c_cands:
        return None
    cc = min(c_cands, key=lambda j: l[j])
    st_low = int(np.argmin(l[lo:i + 1])) + lo
    off_cc = h[a] - l[cc]
    off_wk = h[a] - l[st_low]
    if off_wk <= off_cc:
        return None
    tr_i = h[a] + slope * (i - a)
    return tr_i, tr_i - off_cc, tr_i - off_wk


bars = rp._load_bars()
rows: list[dict[str, Any]] = []
n_stock = 0
for code, df in bars.items():
    if code.startswith(("4", "8", "92")) or len(df) < 110:
        continue
    n_stock += 1
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    dtl = [str(x)[:10] for x in df["date"]]
    ph = pivots_of(h, "high")
    pl = pivots_of(l, "low")
    n = len(c)
    prev_zone = ""
    for i in range(WIN + K, n - 11):
        ln = lines_at(h, l, ph, pl, i, i - WIN)
        if ln is None:
            prev_zone = ""
            continue
        tr, st, wk = ln
        z = ("上攻" if c[i] > tr else "强势" if c[i] > st else "弱势" if c[i] > wk else "死亡")
        row = {"code": code, "date": dtl[i], "zone": z, "event": "",
               "t1": (c[i + 1] / c[i] - 1) * 100, "t5": (c[i + 5] / c[i] - 1) * 100,
               "t10": (c[i + 10] / c[i] - 1) * 100}
        if prev_zone and z == "上攻" and prev_zone in ("死亡", "弱势"):
            row["event"] = "突破趋势线→上攻"
        if prev_zone and z == "死亡" and prev_zone != "死亡":
            row["event"] = "跌破反转线→死亡"
        prev_zone = z
        rows.append(row)

d = pd.DataFrame(rows)
print(f"个股 {n_stock} 只 · 有效结构bar {len(d)}")
print("分区分布:", d["zone"].value_counts().to_dict())
print()
print("===== 个股·四区前向收益分层 =====")
for z in ("上攻", "强势", "弱势", "死亡"):
    g = d[d["zone"] == z].dropna(subset=["t5", "t10"])
    if len(g) < 10:
        print(f"  {z}: 样本不足"); continue
    print(f"  {z}: {len(g)}件 T+1 {g['t1'].mean():+.2f}% | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== 个股·突破趋势线事件（死亡/弱势→上攻）=====")
g = d[d["event"] == "突破趋势线→上攻"].dropna(subset=["t5", "t10"])
if len(g):
    print(f"  {len(g)}件: T+1 {g['t1'].mean():+.2f}%/{(g['t1']>0).mean()*100:.0f}%"
          f" | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== 个股·跌破反转线事件（死亡地带确认）=====")
g = d[d["event"] == "跌破反转线→死亡"].dropna(subset=["t5", "t10"])
if len(g):
    print(f"  {len(g)}件: T+1 {g['t1'].mean():+.2f}%/{(g['t1']>0).mean()*100:.0f}%"
          f" | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
d.drop(columns=["event"]).to_json("/tmp/three_lines_stocks.json", orient="records", force_ascii=False)
json.dump(d.to_dict("records"), open(ARCHIVE, "w", encoding="utf-8"), ensure_ascii=False)
print(f"\n归档: {ARCHIVE}")
