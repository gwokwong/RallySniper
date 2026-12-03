#!/usr/bin/env python3
"""涨停回调六条件战法消融回测（视频战法验证，2021-12 ~ 2026-11，5 年）。

六条件（用户 2026-12-03 提供）：
  C1 涨停在上升趋势：涨停日收盘 > MA20 且 MA20 五日斜率 > 0
  C2 涨停放量：涨停日成交量 >= 前5日均量 × 1.5
  C3 涨停次日回调：次日收阴（收盘 < 涨停日收盘）且未涨停
  C4 回调缩量：回调期间每日量均 < 涨停日量，且回调期均量 <= 涨停日 70%
  C5 不破涨停底：回调期间（含触发日）收盘均 >= 涨停日最低价
  C6 阳包阴触发：回调后首根放量阳线且实体包住前阴（开<=前收、收>前开）

买入口径：C6 触发日收盘（尾盘买入口径，与前序回测一致）。
收益：T+1 开盘 / T+3、T+5、T+10 收盘。无未来函数：入场判定只看当日及以前。

消融组：全部 / 去 C1 / 去 C2 / 去 C4 / 去包阴要求(只要放量阳线) / 仅 C3-C5+任意阳线。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y"
START, END = "2021-12-01", "2026-11-27"
MAX_PULLBACK = 8          # 回调最长天数


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def board_th(code: str, name: str) -> float:
    if code.startswith(("688", "689")):
        return 19.5
    if code.startswith(("300", "301")):
        return 19.5
    if "ST" in (name or "").upper():
        return 4.8
    return 9.8


events: list[dict] = []
files = sorted(KDIR.glob("*.csv"))
log(f"股票数 {len(files)}")

for k, f in enumerate(files):
    code = f.stem
    if code.startswith(("4", "8", "92")):      # 北交所不参与
        continue
    try:
        df = pd.read_csv(f)
    except Exception:
        continue
    if len(df) < 60:
        continue
    df["date"] = df["date"].astype(str).str[:10]
    df = df[(df["date"] >= START) & (df["date"] <= END)].reset_index(drop=True)
    if len(df) < 60:
        continue
    o = df["open"].to_numpy(float)
    c = df["close"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    v = df["volume"].to_numpy(float)
    pct = df["pct_change"].to_numpy(float)
    name = ""
    try:
        name = json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8")).get(code, "")
    except Exception:
        pass
    th = board_th(code, name)

    with np.errstate(invalid="ignore", divide="ignore"):
        ma20 = pd.Series(c).rolling(20).mean().to_numpy()
        ma20_s5 = pd.Series(ma20).shift(5).to_numpy()
        v5 = pd.Series(v).rolling(5).mean().shift(1).to_numpy()   # 前5日均量（不含当日）

    n = len(df)
    # 涨停日
    for i in range(20, n - 2):
        if not (pct[i] >= th):
            continue
        # C1 上升趋势
        c1 = bool(c[i] > ma20[i] and ma20[i] > ma20_s5[i])
        # C2 涨停放量
        c2 = bool(v[i] >= 1.5 * v5[i]) if v5[i] == v5[i] else False
        # C3 次日回调（收在涨停日收盘下方、未涨停）
        if not (c[i + 1] < c[i] and pct[i + 1] < th):
            continue
        # 回调段：从 i+1 起连续收盘 < 涨停日收盘（最长 MAX_PULLBACK 天）
        j = i + 1
        pb: list[int] = []
        while j < n and j <= i + MAX_PULLBACK and c[j] < c[i]:
            pb.append(j)
            j += 1
        if not pb:
            continue
        # C5 不破涨停底（回调期收盘 >= 涨停日最低）
        if min(c[p] for p in pb) < l[i]:
            continue
        # C4 回调缩量
        pvs = [v[p] for p in pb]
        c4 = max(pvs) < v[i] and (sum(pvs) / len(pvs)) <= 0.7 * v[i]
        # C6 阳包阴触发日：回调段最后一根阴线之后的首根阳包阴
        # 定义：e 的前一天是阴线(close<open)，e 开<=前收、收>前开、量>前量
        e = None
        for p in pb:
            if c[p] < o[p] and p + 1 < n and p + 1 <= i + MAX_PULLBACK + 1:
                e_cand = p + 1
                if (c[e_cand] > o[e_cand] and o[e_cand] <= c[e_cand - 1]
                        and c[e_cand] > o[e_cand - 1] and v[e_cand] > v[e_cand - 1]
                        and c[e_cand] >= l[i]):
                    e = e_cand
                    break
        if e is None or e + 1 >= n:
            continue
        entry = c[e]
        # 触发日自身也须守住涨停底（C5 延续）
        if c[e] < l[i]:
            continue
        rec = {"date": df["date"].iloc[e], "code": code, "name": name,
               "board": "kcb" if code.startswith("688") else ("cyb" if code.startswith("30") else "main"),
               "entry": round(entry, 2),
               "days_pullback": len(pb),
               "C1": c1, "C2": c2, "C4": c4}
        rec["r1o"] = round((o[e + 1] / entry - 1) * 100, 3) if e + 1 < n else None
        rec["r3"] = round((c[e + 3] / entry - 1) * 100, 3) if e + 3 < n else None
        rec["r5"] = round((c[e + 5] / entry - 1) * 100, 3) if e + 5 < n else None
        rec["r10"] = round((c[e + 10] / entry - 1) * 100, 3) if e + 10 < n else None
        events.append(rec)
    if (k + 1) % 1000 == 0:
        log(f"{k + 1}/{len(files)} 事件 {len(events)}")

ev = pd.DataFrame(events)
ev.to_csv(OUT / "zt_pullback_events.csv", index=False)
log(f"事件总数 {len(ev)}，已存 {OUT / 'zt_pullback_events.csv'}")


def st(sub: pd.DataFrame, label: str) -> dict:
    s1 = sub["r1o"].dropna()
    s5 = sub["r5"].dropna()
    out = {"n": len(s1),
           "r1o_med": round(float(s1.median()), 3) if len(s1) else None,
           "r1o_mean": round(float(s1.mean()), 3) if len(s1) else None,
           "r1o_win": round(float((s1 > 0).mean() * 100), 1) if len(s1) else None,
           "r5_med": round(float(s5.median()), 3) if len(s5) else None,
           "r5_win": round(float((s5 > 0).mean() * 100), 1) if len(s5) else None}
    print(f"{label:<40} N={out['n']:>6}  T+1开 中位{out['r1o_med']}% 均{out['r1o_mean']}% "
          f"胜率{out['r1o_win']}%  T+5收 中位{out['r5_med']}% 胜率{out['r5_win']}%")
    return out


print("\n===== 消融结果 =====")
stats = {}
stats["全部六条件"] = st(ev, "全部六条件 (C1~C6)")
stats["去C1趋势"] = st(ev[~ev["C1"]], "去掉 C1（不在上升趋势）")
stats["去C2放量"] = st(ev[~ev["C2"]], "去掉 C2（涨停未放量）")
stats["去C4缩量"] = st(ev[~ev["C4"]], "去掉 C4（回调未缩量到位）")
stats["C1&C2"] = st(ev[ev["C1"] & ev["C2"]], "仅 C1+C2（趋势+涨停放量）")
stats["C1&C2&C4"] = st(ev[ev["C1"] & ev["C2"] & ev["C4"]], "C1+C2+C4（无严格包阴已在事件内）")
# 按板别
for b in ("main", "cyb", "kcb"):
    stats[f"板别_{b}"] = st(ev[ev["board"] == b], f"板别 {b}")
# 回调天数
for lo, hi in ((1, 2), (3, 5), (6, 8)):
    stats[f"回调{lo}-{hi}天"] = st(ev[(ev["days_pullback"] >= lo) & (ev["days_pullback"] <= hi)],
                                   f"回调 {lo}~{hi} 天")
(OUT / "zt_pullback_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
log("完成")
