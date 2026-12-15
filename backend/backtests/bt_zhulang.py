"""主升浪关键点回测：样本解剖（会稽山 601579 / 上海贝岭 600171，2026-12）驱动的机械规则。

样本共同特征：
  A 低位首板启动（会稽山型）：深跌 ≥20% 后缩量窄幅横盘 → 首板涨停；
  B 涨停后横盘二板（上海贝岭型）：首板 → 2~3 日缩量横盘不破涨停日开盘 → 二板；
  C 持续上升无涨停：20 日涨 10~35%、无涨停、多头排列、低回撤、量能温和。

口径：日线代理、T+1 开盘价入场（可成交口径，封板价入场另行标注）；收益含
同窗口上证对齐残差（防牛市贝塔假象）。数据 data/kline_cache_5y（2021-12~2026-11）。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
KDIR = HERE.parent / "data" / "kline_cache_5y"
OUT = HERE / "bt5y" / "zhulang_stats.json"
IDX = HERE / "bt5y" / "index_sh000001.json"

TH = lambda code: 19.5 if code.startswith(("300", "301", "688", "689")) else 9.7


def load_index() -> dict[str, float]:
    raw = json.loads(IDX.read_text())
    if isinstance(raw, dict):
        return {str(k)[:10]: float(v["close"] if isinstance(v, dict) else v)
                for k, v in raw.items()}
    return {}


def limit_day(pct: float, code: str) -> bool:
    return pct >= TH(code)


def detect(df: pd.DataFrame, code: str) -> dict[str, list[dict]]:
    c = df["close"].astype(float).to_numpy()
    o = df["open"].astype(float).to_numpy()
    h = df["high"].astype(float).to_numpy()
    l = df["low"].astype(float).to_numpy()
    p = df["pct_change"].astype(float).to_numpy()
    v = df["volume"].astype(float).to_numpy()
    dates = [str(x)[:10] for x in df["date"]]
    n = len(c)
    out: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    if n < 80:
        return out
    thr = TH(code)
    ma5 = pd.Series(c).rolling(5).mean().to_numpy()
    ma10 = pd.Series(c).rolling(10).mean().to_numpy()
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    v5 = pd.Series(v).rolling(5).mean().to_numpy()
    v20 = pd.Series(v).rolling(20).mean().to_numpy()
    v60 = pd.Series(v).rolling(60, min_periods=30).mean().to_numpy()
    hh60 = pd.Series(h).rolling(60).max().to_numpy()

    def fwd(i: int, entry: float) -> dict | None:
        if entry <= 0 or not np.isfinite(entry):
            return None
        rec: dict = {}
        for k, tag in ((1, "t1"), (5, "t5"), (10, "t10"), (20, "t20")):
            rec[tag] = (c[i + k] / entry - 1) * 100 if i + k < n else None
        return rec

    # ---- A 低位首板启动 ----
    for i in range(70, n - 21):
        if not limit_day(p[i], code):
            continue
        prev20 = p[max(0, i - 20):i]
        if (prev20 >= thr).any():          # 近20日无涨停=首板
            continue
        if hh60[i] <= 0 or c[i] / hh60[i] - 1 > -0.20:   # 距60日高 ≥-20%（低位）
            continue
        seg = slice(i - 5, i)
        rng = (h[seg].max() - l[seg].min()) / c[i - 1]
        if rng > 0.12:                     # 启动前5日窄幅横盘
            continue
        if not (np.isfinite(v60[i]) and v60[i] > 0 and v5[i] < v60[i] * 1.0):
            continue                       # 量能缩至60日均量以下
        r = fwd(i, o[i + 1])
        if r:
            r.update({"date": dates[i], "year": dates[i][:4],
                      "entry": "t1_open", "code": code})
            out["A"].append(r)

    # ---- B 涨停后横盘二板 ----
    for j in range(70, n - 21):
        if not limit_day(p[j], code):
            continue
        flat_days = 0
        for k in range(j + 1, min(j + 4, n)):
            if c[k] < o[j]:                # 破涨停日开盘=回吐
                break
            if p[k] >= thr or p[k] < -4.0 or p[k] > 5.0:
                break
            if v[k] >= v[j] * 0.9:         # 未缩量
                break
            flat_days += 1
        if flat_days < 2:
            continue
        for t in range(j + 1, min(j + 6, n - 21)):
            if limit_day(p[t], code) and t >= j + 2:   # 横盘≥2日后二板
                r = fwd(t, o[t + 1])
                if r:
                    r.update({"date": dates[t], "year": dates[t][:4],
                              "entry": "t1_open", "code": code,
                              "gap": (o[t] / c[t - 1] - 1) * 100})
                out["B"].append(r)
                break

    # ---- C 持续上升无涨停 ----
    for i in range(70, n - 21):
        if not (np.isfinite(ma20[i]) and ma5[i] > ma10[i] > ma20[i]):
            continue
        r20 = (c[i] / c[i - 20] - 1) * 100
        if not (10 <= r20 <= 35):
            continue
        if (p[i - 19:i + 1] >= thr).any():  # 20日内无涨停
            continue
        run = c[i - 19:i + 1]
        dd = (run / np.maximum.accumulate(run) - 1).min() * 100
        if dd < -8:                        # 20日内最大回撤≤8%
            continue
        if np.isfinite(v60[i]) and v60[i] > 0 and v20[i] > v60[i] * 1.8:
            continue                       # 量能温和（20日均量≤60日均量1.8x）
        r = fwd(i, o[i + 1])
        if r:
            r.update({"date": dates[i], "year": dates[i][:4],
                      "entry": "t1_open", "code": code, "r20": r20, "dd": dd})
            out["C"].append(r)
    return out


def agg(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    df = pd.DataFrame(rows)
    out: dict = {"n": len(df)}
    for tag in ("t1", "t5", "t10", "t20"):
        s = df[tag].dropna()
        if len(s):
            out[tag] = round(float(s.mean()), 2)
            out[tag + "_win"] = round(float((s > 0).mean() * 100), 1)
    return out


def neutralize(rows: list[dict], idx: dict[str, float]) -> list[dict]:
    """减同窗口上证收益（防贝塔假象）。"""
    days = sorted(idx)
    arr = np.array([idx[d] for d in days])
    pos = {d: i for i, d in enumerate(days)}
    out = []
    for r in rows:
        i = pos.get(r["date"])
        if i is None:
            continue
        r2 = dict(r)
        for tag, k in (("t1", 1), ("t5", 5), ("t10", 10), ("t20", 20)):
            j = min(i + k, len(days) - 1)
            if j > i and r.get(tag) is not None:
                r2[tag] = round(r[tag] - (arr[j] / arr[i] - 1) * 100, 2)
        out.append(r2)
    return out


def main() -> None:
    idx = load_index()
    buckets: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    files = sorted(KDIR.glob("*.csv"))
    print(f"主升浪回测：{len(files)} 只", flush=True)
    for f in files:
        code = f.stem
        try:
            df = pd.read_csv(f)
        except Exception:
            continue
        if len(df) < 80:
            continue
        res = detect(df, code)
        for k, rows in res.items():
            buckets[k].extend(rows)

    result: dict[str, dict] = {}
    for k, rows in buckets.items():
        result[k] = {"raw": agg(rows)}
        neu = neutralize(rows, idx)
        result[k]["neutral"] = agg(neu)
        result[k]["by_year"] = {}
        for y in sorted({r["year"] for r in rows}):
            result[k]["by_year"][y] = agg([r for r in rows if r["year"] == y])

    # C 规则消融：回撤阈值、涨幅档
    print("\n== 结果 ==")
    for k in ("A", "B", "C"):
        print(f"\n[{k}] raw={result[k]['raw']}  neutral={result[k]['neutral']}")
        for y, r in result[k]["by_year"].items():
            print(f"   {y}: {r}")

    # C 消融：按 20 日涨幅分桶
    for lo, hi, tag in ((10, 15, "10-15"), (15, 25, "15-25"), (25, 35, "25-35")):
        sub = [r for r in buckets["C"] if lo <= r["r20"] < hi]
        print(f"C涨幅{tag}: raw={agg(sub)} neutral={agg(neutralize(sub, idx))}")
    # C 消融：回撤更紧（≤4%）
    sub = [r for r in buckets["C"] if r["dd"] >= -4]
    print(f"C回撤≤4%: raw={agg(sub)} neutral={agg(neutralize(sub, idx))}")

    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"\n输出 {OUT}")


if __name__ == "__main__":
    main()
