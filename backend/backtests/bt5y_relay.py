"""一进二 / 二进三 / 集合竞价 三方向指标回测（2021-12 ~ 2026-11，全市场）。

数据：data/kline_cache_5y（腾讯前复权日线）+ data/industry_map_local.json（东财行业）

事件口径：
  - 涨停：涨跌幅∈[阈值-0.3, 阈值+1.5] 且 收盘≥最高×0.995（剔除前复权失真样本）
  - 阈值：主板 9.8 / 创业板科创板 19.8 / 北交 29.8
  - 一进二样本 = T 日 streak==1（首板）；二进三样本 = T 日 streak==2
  - 晋级 = T+1 也封板（sealed）
  - 买入 = T+1 开盘（打板日封板买不到，用次日开盘最接近可交易）
        T+1 一字（开盘即涨停且最低≈最高）标记 unbuyable，晋级率仍统计、收益不计

特征（全部为 T 日收盘及之前可知，gap_next 为 T+1 竞价可知）：
  gap_open    T 日竞价开盘涨幅（open/pre_close-1）
  gap_next    T+1 竞价开盘涨幅 ← 竞价方向的核心代理
  turnover    T 日换手率
  vr5/vr20    T 日量 / 前 5(20) 日均量
  vprev       T 日量 / T-1 量（二板相对首板放缩量）
  float_mv    流通市值（亿）≈ 成交额 / 换手率
  yizi        T 日一字（开盘即涨停）
  opened      T 日盘中开板（最低价 < 涨停价×0.99）
  close_strg  收盘强度 (close-low)/(high-low)
  dist20h     收盘距前 20 日最高（%）
  dist60h     收盘距前 60 日最高（%）
  pre5/pre20  前 5/20 日涨幅（%）
  above_ma250 站上年线
  ind_limit_n 同行业当日涨停家数（板块效应）
  mkt_limit_n 全市场当日涨停家数（情绪）

收益口径：
  r_c1  T+1 收盘 / T+1 开盘 - 1（打板日浮盈，T+1 当日不可卖）
  r_o1  T+2 开盘 / T+1 开盘 - 1（隔夜，最短可实现）
  r_o2  T+3 开盘
  r_c3  T+3 收盘
  r_c5  T+5 收盘
  r_c10 T+10 收盘
  dd3   T+1~T+3 最低价相对买入价的最大回撤
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
KDIR = ROOT / "data" / "kline_cache_5y"
IND = ROOT / "data" / "industry_map_local.json"
OUT = ROOT / "backtests" / "bt5y"
START = "2021-12-01"

TH = {"main": 9.8, "cyb": 19.8, "kcb": 19.8, "bj": 29.8}


def board_of(code: str) -> str:
    c = str(code).zfill(6)
    if c.startswith(("300", "301")):
        return "cyb"
    if c.startswith(("688", "689")):
        return "kcb"
    if c.startswith(("8", "4", "9")):
        return "bj"
    return "main"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def scan_one(path: Path) -> list[dict]:
    code = path.stem
    try:
        df = pd.read_csv(path, usecols=["date", "open", "high", "low", "close",
                                        "volume", "turnover", "amount"])
    except Exception:  # noqa: BLE001
        return []
    if len(df) < 90:
        return []
    df = df.sort_values("date").reset_index(drop=True)
    n = len(df)
    d = df["date"].to_numpy()
    o = df["open"].to_numpy(np.float64)
    h = df["high"].to_numpy(np.float64)
    lo = df["low"].to_numpy(np.float64)
    c = df["close"].to_numpy(np.float64)
    v = df["volume"].to_numpy(np.float64)
    to = df["turnover"].to_numpy(np.float64)
    amt = df["amount"].to_numpy(np.float64)
    if not np.isfinite(c[-1]) or c[-1] <= 0:
        return []

    th = TH[board_of(code)]
    prev_c = np.concatenate([[np.nan], c[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = (c / prev_c - 1.0) * 100.0
        gap = (o / prev_c - 1.0) * 100.0
    pct = np.nan_to_num(pct, nan=0.0, posinf=0.0, neginf=0.0)
    gap = np.nan_to_num(gap, nan=0.0, posinf=0.0, neginf=0.0)

    sealed = np.zeros(n, dtype=bool)
    for i in range(1, n):
        if th - 0.3 <= pct[i] <= th + 1.5 and c[i] >= h[i] * 0.995 and h[i] > 0:
            sealed[i] = True

    streak = np.zeros(n, dtype=np.int32)
    run = 0
    for i in range(1, n):
        run = run + 1 if sealed[i] else 0
        streak[i] = run

    # 滚动特征（pandas 实现，索引对齐）
    vs = pd.Series(v)
    vr5 = (vs / vs.shift(1).rolling(5).mean()).to_numpy()
    vr20 = (vs / vs.shift(1).rolling(20).mean()).to_numpy()
    vprev = (vs / vs.shift(1)).to_numpy()
    cs = pd.Series(c)
    ma250 = cs.rolling(250).mean().to_numpy()
    hh20 = pd.Series(h).rolling(20).max().shift(1).to_numpy()
    hh60 = pd.Series(h).rolling(60).max().shift(1).to_numpy()
    pre5 = (cs / cs.shift(5) - 1.0).to_numpy() * 100.0
    pre20 = (cs / cs.shift(20) - 1.0).to_numpy() * 100.0

    rows: list[dict] = []
    for i in range(65, n - 1):
        if not sealed[i] or streak[i] > 4:
            continue
        if d[i] < START:
            continue
        j = i + 1
        limit_px = round(float(c[i]) * (1 + th / 100), 2)
        yizi = bool(o[i] >= limit_px * 0.995)
        opened = bool(lo[i] < limit_px * 0.99)
        rng = float(h[i] - lo[i])
        close_strg = round(float((c[i] - lo[i]) / rng), 3) if rng > 0 else 1.0
        fmv = float(amt[i] / (to[i] / 100.0) / 1e8) if to[i] and to[i] > 0 else np.nan

        buy = float(o[j])
        gap_next = (buy / float(c[i]) - 1.0) * 100.0 if buy > 0 else np.nan
        unbuyable = bool(gap_next >= th - 0.5 and lo[j] >= h[j] * 0.995)
        promote = bool(sealed[j])
        touch = bool(h[j] >= round(float(c[i]) * (1 + th / 100), 2) * 0.995)

        def fwd_c(k: int) -> float:
            t = i + k
            if t >= n or buy <= 0:
                return np.nan
            return round((float(c[t]) / buy - 1.0) * 100.0, 2)

        def fwd_o(k: int) -> float:
            t = i + k
            if t >= n or buy <= 0:
                return np.nan
            return round((float(o[t]) / buy - 1.0) * 100.0, 2)

        dd3 = np.nan
        if i + 3 < n and buy > 0:
            dd3 = round((float(lo[i + 1:i + 4].min()) / buy - 1.0) * 100.0, 2)

        rows.append({
            "date": d[i], "code": code, "board": board_of(code), "streak": int(streak[i]),
            "pct": round(float(pct[i]), 2), "price": round(float(c[i]), 2),
            "gap_open": round(float(gap[i]), 2),
            "gap_next": round(float(gap_next), 2) if np.isfinite(gap_next) else np.nan,
            "turnover": round(float(to[i]), 2) if np.isfinite(to[i]) else np.nan,
            "turnover_prev": round(float(to[i - 1]), 2) if np.isfinite(to[i - 1]) else np.nan,
            "vr5": round(float(vr5[i]), 2) if np.isfinite(vr5[i]) else np.nan,
            "vr20": round(float(vr20[i]), 2) if np.isfinite(vr20[i]) else np.nan,
            "vprev": round(float(vprev[i]), 2) if np.isfinite(vprev[i]) else np.nan,
            "float_mv": round(fmv, 1) if np.isfinite(fmv) else np.nan,
            "yizi": yizi, "opened": opened, "close_strg": close_strg,
            "dist20h": round(float((c[i] / hh20[i] - 1) * 100), 2) if np.isfinite(hh20[i]) else np.nan,
            "dist60h": round(float((c[i] / hh60[i] - 1) * 100), 2) if np.isfinite(hh60[i]) else np.nan,
            "pre5": round(float(pre5[i]), 2) if np.isfinite(pre5[i]) else np.nan,
            "pre20": round(float(pre20[i]), 2) if np.isfinite(pre20[i]) else np.nan,
            "above_ma250": bool(np.isfinite(ma250[i]) and c[i] > ma250[i]),
            "promote": promote, "unbuyable": unbuyable, "touch_limit": touch,
            "r_c1": fwd_c(1), "r_o1": fwd_o(2), "r_o2": fwd_o(3),
            "r_c3": fwd_c(3), "r_c5": fwd_c(5), "r_c10": fwd_c(10), "dd3": dd3,
        })
    return rows


def main() -> None:
    t0 = time.time()
    files = sorted(KDIR.glob("*.csv"))
    log(f"开始：{len(files)} 只股票")
    all_rows: list[dict] = []
    for k, p in enumerate(files, 1):
        all_rows.extend(scan_one(p))
        if k % 800 == 0:
            log(f"进度 {k}/{len(files)}  事件 {len(all_rows)}  {time.time() - t0:.0f}s")

    df = pd.DataFrame(all_rows)
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT / "relay_raw.csv", index=False, encoding="utf-8-sig")
    log(f"原始事件 {len(df)}")

    # 市场情绪：当日全市场涨停家数 / 其中首板·二板家数
    g = df.groupby("date")
    mkt = pd.DataFrame({
        "mkt_limit_n": g.size(),
        "mkt_first_n": g["streak"].apply(lambda s: int((s == 1).sum())),
        "mkt_second_n": g["streak"].apply(lambda s: int((s == 2).sum())),
    }).reset_index()
    df = df.merge(mkt, on="date", how="left")

    # 板块效应：同行业当日涨停家数
    if IND.exists():
        imap = json.loads(IND.read_text(encoding="utf-8"))
        df["industry"] = df["code"].map(lambda x: imap.get(str(x).zfill(6)))
        sub = df.dropna(subset=["industry"])
        ind = sub.groupby(["date", "industry"]).size().rename("ind_limit_n").reset_index()
        df = df.merge(ind, on=["date", "industry"], how="left")
        log(f"行业覆盖 {df['industry'].notna().mean() * 100:.1f}%")
    else:
        df["industry"] = None
        df["ind_limit_n"] = np.nan

    df.to_csv(OUT / "relay_events.csv", index=False, encoding="utf-8-sig")
    log(f"完成 {len(df)} 事件 -> {OUT / 'relay_events.csv'}  {time.time() - t0:.0f}s")
    log(f"分streak: {df['streak'].value_counts().sort_index().to_dict()}")
    return


if __name__ == "__main__":
    sys.exit(main())
