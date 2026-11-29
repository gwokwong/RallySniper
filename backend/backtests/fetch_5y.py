"""补齐 5 年全市场前复权日线（腾讯源），供 2021-12 ~ 2026-11 长周期回测。

输出：
- backend/data/kline_cache_5y/{code}.csv  列：date open close high low volume turnover amount pct_change
- backend/data/index_5y/sh000001.csv      上证指数日线（大盘环境闸门）
不覆盖现有 kline_cache（实盘回放用 260 日缓存），避免互相污染。
断点续跑：已存在且末根日期达标、行数达标的文件跳过。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
OUT = BASE / "data" / "kline_cache_5y"
IDX = BASE / "data" / "index_5y"
SRC = BASE / "data" / "kline_cache"
START = "20210101"
END = "20261127"
MIN_BARS = 1200
LOG = BASE / "backtests" / "bt5y" / "fetch.log"

OUT.mkdir(parents=True, exist_ok=True)
IDX.mkdir(parents=True, exist_ok=True)
LOG.parent.mkdir(parents=True, exist_ok=True)

_lock = threading.Lock()
_done = {"ok": 0, "skip": 0, "fail": 0}


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with _lock:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def universe() -> list[str]:
    codes = {p.stem for p in SRC.glob("*.csv")}
    try:
        names = json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8"))
        codes |= set(names.keys())
    except Exception:  # noqa: BLE001
        pass
    out = []
    for c in sorted(codes):
        c = str(c).zfill(6)
        if len(c) != 6 or not c.isdigit():
            continue
        if c.startswith(("4", "8", "92")):  # 北交/新三板剔除（与实盘 pass_filter 同口径）
            continue
        if not c.startswith(("60", "68", "00", "30")):
            continue
        out.append(c)
    return out


def fetch_one(code: str) -> bool:
    import akshare as ak

    dst = OUT / f"{code}.csv"
    if dst.exists():
        try:
            old = pd.read_csv(dst, usecols=["date"])
            if len(old) >= MIN_BARS and str(old["date"].iloc[-1])[:10] >= "2026-11-20":
                with _lock:
                    _done["skip"] += 1
                return True
        except Exception:  # noqa: BLE001
            pass
    sym = ("sh" if code.startswith(("60", "68", "9")) else "sz") + code
    for attempt in range(2):
        try:
            df = ak.stock_zh_a_hist_tx(symbol=sym, start_date=START, end_date=END, adjust="qfq")
            if df is None or len(df) < 60:
                return False
            df = df.copy()
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            for c in ("open", "close", "high", "low", "volume", "amount"):
                if c in df.columns:
                    df[c] = pd.to_numeric(df[c], errors="coerce")
            if "turnover" in df.columns:
                df["turnover"] = pd.to_numeric(df["turnover"], errors="coerce") * 100  # 腾讯为小数比例
            else:
                df["turnover"] = 0.0
            if "amount" not in df.columns:
                df["amount"] = 0.0
            df = df.dropna(subset=["open", "close", "high", "low"]).sort_values("date").reset_index(drop=True)
            df["pct_change"] = df["close"].pct_change() * 100
            df["pct_change"] = df["pct_change"].fillna(0.0)
            cols = ["date", "open", "close", "high", "low", "volume", "turnover", "amount", "pct_change"]
            df[cols].to_csv(dst, index=False)
            with _lock:
                _done["ok"] += 1
            return True
        except Exception as exc:  # noqa: BLE001
            if attempt == 0:
                time.sleep(1.0)
                continue
            log(f"FAIL {code} {str(exc)[:90]}")
    with _lock:
        _done["fail"] += 1
    return False


def fetch_index() -> None:
    import akshare as ak

    dst = IDX / "sh000001.csv"
    try:
        try:
            df = ak.index_zh_daily_sina(symbol="sh000001")
        except Exception:  # noqa: BLE001
            df = ak.stock_zh_index_daily(symbol="sh000001")
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df[df["date"] >= "2020-09-01"].reset_index(drop=True)
        df.to_csv(dst, index=False)
        log(f"index ok {len(df)} bars {df['date'].iloc[0]}~{df['date'].iloc[-1]}")
    except Exception as exc:  # noqa: BLE001
        log(f"index FAIL {exc}")


def main() -> None:
    codes = universe()
    log(f"universe {len(codes)} codes, start={START} end={END}")
    fetch_index()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(fetch_one, c): c for c in codes}
        for n, fut in enumerate(as_completed(futs), 1):
            try:
                fut.result()
            except Exception:  # noqa: BLE001
                pass
            if n % 200 == 0:
                log(f"progress {n}/{len(codes)} ok={_done['ok']} skip={_done['skip']} fail={_done['fail']} "
                    f"{time.time() - t0:.0f}s")
    log(f"done ok={_done['ok']} skip={_done['skip']} fail={_done['fail']} {time.time() - t0:.0f}s")


if __name__ == "__main__":
    sys.path.insert(0, str(BASE))
    main()
