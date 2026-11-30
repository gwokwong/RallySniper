"""全市场涨停 × 量能专项回测（2021-12 ~ 2026-11）。

检验「缩量涨停 / 放量涨停」类经验说法：
  1) 首板必须放量（低位首板缩量=庄股套路）？
  2) 二板必须缩量（锁仓），二板放量=分歧要砸盘？
  3) 三板/四板放量换手是好事（空中加油）？
  4) 高位缩量加速=见顶？

口径：
  - 涨停判定按板块阈值（主板9.8 / 创业板科创板19.8 / 北交29.8），且收盘价≥最高价99.5%（封板）
  - streak = 截至当日的连续涨停天数
  - vr5 = 当日量 / 前5日均量；vprev = 当日量 / 昨日量（衡量"较昨日放/缩"）
  - 买入=次日开盘（涨停当日封板通常买不到，故用 T+1 开盘，更接近可交易）
  - 卖出=持有 N 日后收盘（N=1/3/5/10），不做止损（纯检验量能信息含量）
  - 剔除次日一字板无法买入（开盘即涨停）的样本，避免高估
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
KDIR = ROOT / "data" / "kline_cache_5y"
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
        df = pd.read_csv(path, usecols=["date", "open", "high", "low", "close", "volume"])
    except Exception:  # noqa: BLE001
        return []
    if len(df) < 80:
        return []
    df = df.sort_values("date").reset_index(drop=True)
    n = len(df)
    d = df["date"].to_numpy()
    o = df["open"].to_numpy(np.float64)
    h = df["high"].to_numpy(np.float64)
    lo = df["low"].to_numpy(np.float64)
    c = df["close"].to_numpy(np.float64)
    v = df["volume"].to_numpy(np.float64)
    if not np.isfinite(c[-1]) or c[-1] <= 0:
        return []

    prev_c = np.concatenate([[np.nan], c[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = (c / prev_c - 1.0) * 100.0
    pct = np.nan_to_num(pct, nan=0.0, posinf=0.0, neginf=0.0)
    th = TH[board_of(code)]

    # 封板涨停（收盘贴最高价）
    sealed = np.zeros(n, dtype=bool)
    for i in range(1, n):
        # 上限保护：腾讯前复权序列偶发涨跌幅失真（如 000001 单日 12.62%），
        # 同时对上市首日/次新无涨跌幅限制的样本天然过滤
        if th - 0.3 <= pct[i] <= th + 1.5 and c[i] >= h[i] * 0.995 and h[i] > 0:
            sealed[i] = True

    # 连板计数
    streak = np.zeros(n, dtype=np.int32)
    run = 0
    for i in range(1, n):
        run = run + 1 if sealed[i] else 0
        streak[i] = run

    # 量能：vr5（对前5日均量）、vprev（对昨日量）
    vr5 = np.ones(n)
    vprev = np.ones(n)
    for i in range(n):
        if i >= 1 and v[i - 1] > 0:
            vprev[i] = v[i] / v[i - 1]
        if i >= 6:
            base = v[i - 5:i].mean()
            if base > 0:
                vr5[i] = v[i] / base

    # 位置：距 60 日最高、近 20 日涨幅
    dist60 = np.full(n, np.nan)
    g20 = np.full(n, np.nan)
    for i in range(n):
        if i >= 60:
            dist60[i] = (c[i] / h[i - 59:i + 1].max() - 1.0) * 100.0
        if i >= 20 and c[i - 20] > 0:
            g20[i] = (c[i] / c[i - 20] - 1.0) * 100.0

    rows: list[dict] = []
    for i in range(65, n):
        if not sealed[i]:
            continue
        if d[i] < START:
            continue
        j = i + 1  # T+1 开盘买入
        if j >= n:
            continue
        buy = o[j]
        if buy <= 0 or not np.isfinite(buy):
            continue
        # 次日一字板买不到（开盘即涨停且全天最低=最高附近）
        if lo[j] > 0 and (o[j] / c[i] - 1.0) * 100.0 >= th - 0.5 and lo[j] >= h[j] * 0.995:
            continue
        fwd = {}
        for k in (1, 3, 5, 10):
            t = i + k
            fwd[f"f{k}"] = round((c[t] / buy - 1.0) * 100.0, 2) if t < n else np.nan
        rows.append({
            "date": d[i],
            "code": code,
            "board": board_of(code),
            "streak": int(streak[i]),
            "pct": round(float(pct[i]), 2),
            "vr5": round(float(vr5[i]), 3),
            "vprev": round(float(vprev[i]), 3),
            "dist60h": round(float(dist60[i]), 2) if np.isfinite(dist60[i]) else np.nan,
            "g20": round(float(g20[i]), 2) if np.isfinite(g20[i]) else np.nan,
            "price": round(float(c[i]), 2),
            "gap_next": round((o[j] / c[i] - 1.0) * 100.0, 2),
            **fwd,
        })
    return rows


def main() -> None:
    t0 = time.time()
    files = sorted(KDIR.glob("*.csv"))
    log(f"开始：{len(files)} 只股票")
    all_rows: list[dict] = []
    for k, p in enumerate(files, 1):
        all_rows.extend(scan_one(p))
        if k % 500 == 0:
            log(f"进度 {k}/{len(files)}  事件 {len(all_rows)}  {time.time() - t0:.0f}s")

    df = pd.DataFrame(all_rows)
    OUT.mkdir(parents=True, exist_ok=True)
    dst = OUT / "limitup_volume.csv"
    df.to_csv(dst, index=False, encoding="utf-8-sig")
    log(f"完成：{len(df)} 个涨停事件 -> {dst}  {time.time() - t0:.0f}s")
    log(f"连板分布 {df['streak'].value_counts().sort_index().head(8).to_dict()}")


if __name__ == "__main__":
    sys.exit(main())
