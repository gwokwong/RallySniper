"""补测：B' 横盘第2日尾盘入场（赌二板，可成交口径）+ C' 动量早段（r20 5-15%）。"""
import json
from pathlib import Path
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
KDIR = HERE.parent / "data" / "kline_cache_5y"
IDX = HERE / "bt5y" / "index_sh000001.json"
TH = lambda code: 19.5 if code.startswith(("300", "301", "688", "689")) else 9.7

idx_raw = json.loads(IDX.read_text())
idx = {str(k)[:10]: float(v["close"] if isinstance(v, dict) else v) for k, v in idx_raw.items()}
days = sorted(idx)
arr = np.array([idx[d] for d in days])
pos = {d: i for i, d in enumerate(days)}

def neu(r, date):
    i = pos.get(date)
    if i is None:
        return r
    out = dict(r)
    for tag, k in (("t1", 1), ("t5", 5), ("t10", 10)):
        j = min(i + k, len(days) - 1)
        if j > i and r.get(tag) is not None:
            out[tag] = round(r[tag] - (arr[j] / arr[i] - 1) * 100, 2)
    return out

def agg(rows):
    if not rows:
        return {"n": 0}
    df = pd.DataFrame(rows)
    out = {"n": len(df)}
    for tag in ("t1", "t5", "t10"):
        s = df[tag].dropna()
        if len(s):
            out[tag] = round(float(s.mean()), 2)
            out[tag + "_win"] = round(float((s > 0).mean() * 100), 1)
    return out

B_rows, C_rows = [], []
for f in sorted(KDIR.glob("*.csv")):
    code = f.stem
    try:
        df = pd.read_csv(f)
    except Exception:
        continue
    if len(df) < 80:
        continue
    c = df["close"].astype(float).to_numpy()
    o = df["open"].astype(float).to_numpy()
    p = df["pct_change"].astype(float).to_numpy()
    v = df["volume"].astype(float).to_numpy()
    dates = [str(x)[:10] for x in df["date"]]
    n = len(c)
    thr = TH(code)
    ma5 = pd.Series(c).rolling(5).mean().to_numpy()
    ma10 = pd.Series(c).rolling(10).mean().to_numpy()
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    v20 = pd.Series(v).rolling(20).mean().to_numpy()
    v60 = pd.Series(v).rolling(60, min_periods=30).mean().to_numpy()

    # B' 涨停后横盘：入场=第2个缩量横盘日收盘（当日无涨停可成交），持有到二板或5/10日
    for j in range(70, n - 21):
        if p[j] < thr:
            continue
        flat = 0
        for k in range(j + 1, min(j + 4, n)):
            if c[k] < o[j] or p[k] >= thr or p[k] < -4.0 or p[k] > 5.0 or v[k] >= v[j] * 0.9:
                break
            flat += 1
            if flat == 2:  # 第2个横盘日收盘入场
                e = c[k]
                r = {"date": dates[k], "year": dates[k][:4],
                     "t1": (c[k + 1] / e - 1) * 100 if k + 1 < n else None,
                     "t5": (c[k + 5] / e - 1) * 100 if k + 5 < n else None,
                     "t10": (c[k + 10] / e - 1) * 100 if k + 10 < n else None}
                B_rows.append(r)
                break

    # C' 动量早段：r20 5~15%、无涨停、多头排列、回撤≤4%、量能温和
    for i in range(70, n - 21):
        if not (np.isfinite(ma20[i]) and ma5[i] > ma10[i] > ma20[i]):
            continue
        r20 = (c[i] / c[i - 20] - 1) * 100
        if not (5 <= r20 < 15):
            continue
        if (p[i - 19:i + 1] >= thr).any():
            continue
        run = c[i - 19:i + 1]
        dd = (run / np.maximum.accumulate(run) - 1).min() * 100
        if dd < -4:
            continue
        if np.isfinite(v60[i]) and v60[i] > 0 and v20[i] > v60[i] * 1.8:
            continue
        e = o[i + 1]
        r = {"date": dates[i], "year": dates[i][:4],
             "t1": (c[i + 1] / e - 1) * 100 if i + 1 < n else None,
             "t5": (c[i + 5] / e - 1) * 100 if i + 5 < n else None,
             "t10": (c[i + 10] / e - 1) * 100 if i + 10 < n else None}
        C_rows.append(r)

print("B' 横盘2日尾盘:", agg(B_rows), "neutral:", agg([neu(r, r['date']) for r in B_rows]))
by_year = {}
for r in B_rows:
    by_year.setdefault(r["year"], []).append(r)
for y in sorted(by_year):
    print(f"  {y}:", agg(by_year[y]))

print("\nC' 动量早段:", agg(C_rows), "neutral:", agg([neu(r, r['date']) for r in C_rows]))
by_year = {}
for r in C_rows:
    by_year.setdefault(r["year"], []).append(r)
for y in sorted(by_year):
    print(f"  {y}:", agg(by_year[y]))
