"""集合竞价（开盘竞价）全场回测：竞价 gap × 量能 分档，2021-12 ~ 2026-11。

为什么这样设计：
  - 竞价挂单可以在开盘价成交（9:25 撮合价 = 开盘价），所以「T 日竞价买入 → T+1 卖出」
    是**真实可实现**的口径，不存在日内 T+0 的不可实现问题。
  - 同时给出「竞价卖 vs 收盘卖」的差值（open→close），用于持仓者决策：
    该值显著为负 = 高开就该在竞价走。

三套口径：
  oc   当日 open→close（持仓者：竞价卖出相对收盘卖出的超额）
  o1   T 开盘 → T+1 开盘（竞价买入，持 1 夜，最短可实现）
  c5   T 开盘 → T+5 收盘（竞价买入，持 5 日）
  c20  T 开盘 → T+20 收盘

分档：gap（竞价涨幅）× vr20（量能 = 当日量/前 20 日均量，收盘才知；另给 vprev 版本）
注意 vr20 用**当日**成交量，属于事后信息，仅用于解释「什么样的放量才算承接」；
实盘对应字段是 9:25 的竞价量比（见报告"实时可算/事后可知"标注）。
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
KDIR = ROOT / "data" / "kline_cache_5y"
OUT = ROOT / "backtests" / "bt5y"
START = "2021-12-01"

TH = {"main": 9.8, "cyb": 19.8, "kcb": 19.8, "bj": 29.8}

GAP_EDGES = [-100, -5, -3, -2, -1, 0, 1, 2, 3, 5, 7, 100]
GAP_LABELS = ["<-5", "-5~-3", "-3~-2", "-2~-1", "-1~0", "0~1", "1~2", "2~3", "3~5", "5~7", ">=7"]
VR_EDGES = [0, 0.5, 0.8, 1.2, 2, 3, 5, 1e9]
VR_LABELS = ["<0.5", "0.5~0.8", "0.8~1.2", "1.2~2", "2~3", "3~5", ">=5"]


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


def main() -> None:
    t0 = time.time()
    names = {}
    p = ROOT / "data" / "code_names.json"
    if p.exists():
        try:
            names = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            names = {}

    # 桶: (gap_bin, vr_bin, board) -> 计数与累计
    acc: dict[tuple[int, int, str], list[float]] = defaultdict(lambda: [0, 0.0, 0, 0.0, 0, 0.0, 0, 0.0, 0])
    files = sorted(KDIR.glob("*.csv"))
    log(f"开始 {len(files)} 只")
    nbar = 0
    for k, fp in enumerate(files, 1):
        code = fp.stem
        if code.startswith(("4", "8", "9")):
            continue  # 北交不做
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm:
            continue
        try:
            df = pd.read_csv(fp, usecols=["date", "open", "high", "low", "close", "volume"])
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 40:
            continue
        df = df.sort_values("date").reset_index(drop=True)
        d = df["date"].to_numpy()
        o = df["open"].to_numpy(np.float64)
        h = df["high"].to_numpy(np.float64)
        lo = df["low"].to_numpy(np.float64)
        c = df["close"].to_numpy(np.float64)
        v = df["volume"].to_numpy(np.float64)
        n = len(df)
        th = TH[board_of(code)]
        prev_c = np.concatenate([[np.nan], c[:-1]])
        with np.errstate(divide="ignore", invalid="ignore"):
            gap = (o / prev_c - 1.0) * 100.0
        vs = pd.Series(v)
        vr20 = (vs / vs.shift(1).rolling(20).mean()).to_numpy()
        idx = np.arange(20, n - 1)
        if len(idx) == 0:
            continue
        ok = np.isfinite(gap[idx]) & np.isfinite(vr20[idx]) & (o[idx] > 0)
        idx = idx[ok]
        if len(idx) == 0:
            continue
        mask_date = np.array([str(d[i]) >= START for i in idx])
        idx = idx[mask_date]
        if len(idx) == 0:
            continue
        nbar += len(idx)
        gb = np.digitize(gap[idx], GAP_EDGES[1:-1])
        vb = np.digitize(vr20[idx], VR_EDGES[1:-1])
        oc = (c[idx] / o[idx] - 1.0) * 100.0
        o1 = np.full(len(idx), np.nan)
        c5 = np.full(len(idx), np.nan)
        c20 = np.full(len(idx), np.nan)
        j1 = idx + 1
        ok1 = j1 < n
        o1[ok1] = (o[j1[ok1]] / o[idx[ok1]] - 1.0) * 100.0
        j5 = idx + 5
        ok5 = j5 < n
        c5[ok5] = (c[j5[ok5]] / o[idx[ok5]] - 1.0) * 100.0
        j20 = idx + 20
        ok20 = j20 < n
        c20[ok20] = (c[j20[ok20]] / o[idx[ok20]] - 1.0) * 100.0
        # 一字/涨停开盘买不到：从 o1/c5/c20 口径剔除
        buyable = gap[idx] < th - 0.5
        bd = board_of(code)
        for gi, vi, x_oc, x_o1, x_c5, x_c20, buy in zip(gb, vb, oc, o1, c5, c20, buyable):
            a = acc[(int(gi), int(vi), bd)]
            a[0] += 1
            a[1] += float(x_oc)
            a[2] += 1 if x_oc > 0 else 0
            if buy:
                if np.isfinite(x_o1):
                    a[3] += float(x_o1)
                    a[4] += 1 if x_o1 > 0 else 0
                    a[5] += 1
                if np.isfinite(x_c5):
                    a[6] += float(x_c5)
                    a[7] += 1 if x_c5 > 0 else 0
                    a[8] += 1
        if k % 800 == 0:
            log(f"{k}/{len(files)}  bars={nbar}  {time.time() - t0:.0f}s")

    rows = []
    for (gi, vi, bd), a in acc.items():
        n = a[0]
        if n < 200:
            continue
        rows.append({
            "board": bd,
            "gap_bin": GAP_LABELS[gi] if 0 <= gi < len(GAP_LABELS) else "?",
            "vr_bin": VR_LABELS[vi] if 0 <= vi < len(VR_LABELS) else "?",
            "gap_lo": GAP_EDGES[gi], "vr_lo": VR_EDGES[vi],
            "n": n,
            "oc_mean": a[1] / n if n else np.nan,
            "oc_win": a[2] / n * 100 if n else np.nan,
            "o1_n": a[5],
            "o1_mean": a[3] / a[5] if a[5] else np.nan,
            "o1_win": a[4] / a[5] * 100 if a[5] else np.nan,
            "c5_n": a[8],
            "c5_mean": a[6] / a[8] if a[8] else np.nan,
            "c5_win": a[7] / a[8] * 100 if a[8] else np.nan,
        })
    df = pd.DataFrame(rows)
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT / "auction_bins.csv", index=False, encoding="utf-8-sig")
    log(f"完成 bars={nbar} 桶={len(df)} -> {OUT / 'auction_bins.csv'}  {time.time() - t0:.0f}s")


if __name__ == "__main__":
    sys.exit(main())
