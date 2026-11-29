"""校验 fast_exit 与实盘 sellwatch._evaluate(confirm) 的首确认日出是否一致。

在现有 260 日缓存上随机抽样，逐笔对比（口径：买入=信号日收盘，卖出=首确认日收盘）。
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import mainwave as mw  # noqa: E402
from app import sellwatch as sw  # noqa: E402
from app.config import effective_config  # noqa: E402
from backtests.bt5y_engine import TH_MAP, board_of, fast_exit  # noqa: E402

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
CACHE = BASE / "data" / "kline_cache"
MAX_HOLD = 120


def main(n_sample: int = 300) -> None:
    cfg = effective_config()
    rules = cfg.sell.model_dump()
    files = sorted(CACHE.glob("*.csv"))
    random.seed(7)
    sample = random.sample(files, min(120, len(files)))
    orig = sw._completed_history
    same = 0
    total = 0
    diffs = []
    for p in sample:
        code = p.stem
        try:
            df = pd.read_csv(p)
            df["date"] = df["date"].astype(str).str[:10]
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 120:
            continue
        nm = code
        ind = mw._indicators(df, code, nm)
        close = ind["close"].to_numpy(np.float64)
        vol = ind["volume"].to_numpy(np.float64)
        vr = np.ones(len(close))
        for j in range(len(close)):
            if j >= 5 and vol[j - 5:j].mean() > 0:
                vr[j] = vol[j] / vol[j - 5:j].mean()
        th = TH_MAP[board_of(code)]
        sealed = (ind["pct_change"].to_numpy(np.float64) >= th) & (close >= ind["high"].to_numpy(np.float64) * 0.995)
        for _ in range(3):
            i = random.randint(65, len(df) - 20)
            cost = float(close[i])
            fast = fast_exit(close, ind["open"].to_numpy(np.float64), ind["high"].to_numpy(np.float64),
                             ind["low"].to_numpy(np.float64), ind["pct_change"].to_numpy(np.float64), vol,
                             ind["ma5"].to_numpy(np.float64), ind["ma10"].to_numpy(np.float64),
                             ind["ma20"].to_numpy(np.float64), vr, sealed, ind["date"].tolist(),
                             i, rules, cost, trail_ma10=False)
            slow = None
            for j in range(i + 1, min(len(df) - 1, i + MAX_HOLD) + 1):
                window = df.iloc[:j]
                sw._completed_history = lambda c, w=window: w
                row = df.iloc[j]
                quote = {"price": float(row["close"]), "open": float(row["open"]),
                         "change_pct": float(row["pct_change"]), "low": float(row["low"]),
                         "volume": float(row["volume"])}
                try:
                    found = sw._evaluate(code, nm, quote, rules, "confirm", cost=cost)
                except Exception:  # noqa: BLE001
                    found = []
                if found:
                    slow = (j, found[0]["strategy"])
                    break
            sw._completed_history = orig
            total += 1
            slow_i = slow[0] if slow else min(len(df) - 1, i + MAX_HOLD)
            if slow_i == fast["i"]:
                same += 1
            else:
                diffs.append((code, df["date"].iloc[i], i, slow_i, fast["i"],
                              slow[1] if slow else "timeout", fast["reason"]))
    print(f"样本 {total} 笔，首确认日一致 {same}（{same / max(total, 1) * 100:.1f}%）")
    for x in diffs[:15]:
        print("DIFF", x)


if __name__ == "__main__":
    main()
