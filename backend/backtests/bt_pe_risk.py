"""PE（TTM）高低与前向收益：全市场抽样回测。

回答用户问题：「PE 过高风险高，历史上回测结果如何？」

口径（避免前视偏差）：
- PE 来源：百度估值 stock_zh_valuation_baidu(市盈率 TTM, 近5年)，每只股票约 600 个
  月末/双周观测点；PE 观测日 d 之后第一个交易日 t 才作为信号日，按 t 日收盘价成交。
- 前向收益：T+1 开盘（可成交口径）、T+5 / T+20 收盘。
- 横截面中性化：按信号日 t 减去当日全样本中位数，剔除大盘同涨同跌。
- 分组：亏损(<0) / 0-15 / 15-30 / 30-60 / 60-100 / >=100。
- 低位子样本：信号日收盘距近 60 日最高 <= -15%（对应用户「现在的低位」语境）。

用法: backend/.venv/bin/python backtests/bt_pe_risk.py
输出: backend/backtests/bt5y/pe_risk_stats.json
"""
from __future__ import annotations

import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

socket.setdefaulttimeout(15)

BASE = Path(__file__).resolve().parents[1]
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y" / "pe_risk_stats.json"
CACHE = BASE / "backtests" / "bt5y" / "pe_history_cache.json"
OUT.parent.mkdir(exist_ok=True, parents=True)
SAMPLE_STEP = 10          # 每 10 只取 1 只，约 500 只，覆盖各市值段
BINS = [(-1e9, 0, "亏损"), (0, 15, "0-15"), (15, 30, "15-30"),
        (30, 60, "30-60"), (60, 100, "60-100"), (100, 1e9, ">=100")]


def fetch_pe(code: str) -> tuple[str, list]:
    try:
        import akshare as ak
        df = ak.stock_zh_valuation_baidu(symbol=code, indicator="市盈率(TTM)", period="近5年")
        rows = [(str(d)[:10], float(v)) for d, v in zip(df["date"], df["value"])
                if pd.notna(v) and np.isfinite(float(v))]
        return code, rows
    except Exception as exc:  # noqa: BLE001
        return code, []


def load_pe(codes: list[str]) -> dict[str, list]:
    cache = {}
    if CACHE.exists():
        try:
            cache = json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    todo = [c for c in codes if c not in cache]
    print(f"PE 历史：缓存 {len(codes) - len(todo)} 只，需抓取 {len(todo)} 只", flush=True)
    if todo:
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(fetch_pe, c): c for c in todo}
            for i, fut in enumerate(as_completed(futs), 1):
                code, rows = fut.result()
                cache[code] = rows
                if i % 100 == 0:
                    print(f"  抓取 {i}/{len(todo)} 只，{time.time() - t0:.0f}s", flush=True)
        CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return {c: cache.get(c, []) for c in codes}


def bin_of(pe: float) -> str:
    for lo, hi, lab in BINS:
        if lo <= pe < hi:
            return lab
    return ">=100"


def stats_block(df: pd.DataFrame) -> dict:
    out = {}
    for lab in [b[2] for b in BINS]:
        sub = df[df["bin"] == lab]
        if sub.empty:
            continue
        rec = {"n": len(sub)}
        for col in ("r1", "r5", "r20"):
            v = sub[col].dropna()
            rec[col] = {
                "mean": round(float(v.mean()), 3) if len(v) else None,
                "median": round(float(v.median()), 3) if len(v) else None,
                "win": round(float((v > 0).mean() * 100), 1) if len(v) else None,
            }
        for col in ("res5", "res20"):
            v = sub[col].dropna()
            rec[col] = round(float(v.mean()), 3) if len(v) else None
        out[lab] = rec
    return out


def main() -> None:
    t0 = time.time()
    files = sorted(KDIR.glob("*.csv"))[::SAMPLE_STEP]
    codes = [p.stem for p in files]
    print(f"抽样 {len(codes)} 只股票（共 {len(list(KDIR.glob('*.csv')))} 只）", flush=True)
    pe_history = load_pe(codes)

    events: list[dict] = []
    for code in codes:
        p = KDIR / f"{code}.csv"
        try:
            bars = pd.read_csv(p, usecols=["date", "open", "close", "high"])
        except Exception:  # noqa: BLE001
            continue
        bars = bars.dropna(subset=["date", "close"])
        bars["date"] = bars["date"].astype(str).str[:10]
        bars = bars.sort_values("date").reset_index(drop=True)
        if len(bars) < 70:
            continue
        highs60 = bars["high"].rolling(60, min_periods=20).max()
        dates = bars["date"].tolist()
        ix = {d: i for i, d in enumerate(dates)}
        for d, pe in pe_history.get(code, []):
            # PE 观测日之后第一个交易日作为信号日（不使用当日盘中信息）
            t = next((i for i, dt in enumerate(dates) if dt > d), None)
            if t is None or t + 20 >= len(bars):
                continue
            c0 = float(bars["close"].iloc[t])
            if not np.isfinite(c0) or c0 <= 0:
                continue
            op1 = float(bars["open"].iloc[t + 1])
            c5 = float(bars["close"].iloc[t + 5])
            c20 = float(bars["close"].iloc[t + 20])
            h60 = highs60.iloc[t]
            dist = float(c0 / h60 - 1) if pd.notna(h60) and h60 > 0 else np.nan
            events.append({
                "code": code, "date": dates[t], "pe": pe, "bin": bin_of(pe),
                "r1": (op1 / c0 - 1) * 100,
                "r5": (c5 / c0 - 1) * 100,
                "r20": (c20 / c0 - 1) * 100,
                "dist60": dist * 100,
                "low": bool(dist * 100 <= -15.0),   # 距 60 日高 ≤ -15% 才是低位
            })

    df = pd.DataFrame(events)
    if df.empty:
        print("无有效事件，退出")
        return
    for col in ("r1", "r5", "r20"):
        df[f"res{col[1:]}"] = df[col] - df.groupby("date")[col].transform("median")
    result = {
        "meta": {
            "sample_stocks": len(codes), "events": len(df),
            "date_range": [df["date"].min(), df["date"].max()],
            "pe_source": "akshare stock_zh_valuation_baidu 市盈率(TTM) 近5年",
            "entry": "PE 观测日之后首个交易日收盘买入",
            "residual": "减去当日全样本中位数（横截面中性化）",
        },
        "all": stats_block(df),
        "low_position": stats_block(df[df["low"]]),
        "high_position": stats_block(df[~df["low"]]),
        "by_year": {},
    }
    for y, g in df.groupby(df["date"].str[:4]):
        result["by_year"][y] = stats_block(g)
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n样本 {len(df)} 事件 / {len(codes)} 只 / {result['meta']['date_range']}")
    for scope in ("all", "low_position"):
        print(f"\n== {scope} ==")
        print(f"{'PE档':<8}{'N':>7}{'T+1开':>9}{'胜率':>8}{'T+5':>9}{'胜率':>8}{'T+20':>9}{'胜率':>8}{'中性T+20':>10}")
        for lab, rec in result[scope].items():
            r1, r5, r20 = rec["r1"], rec["r5"], rec["r20"]
            print(f"{lab:<8}{rec['n']:>7}{r1['mean']:>9.2f}{r1['win']:>7.1f}%"
                  f"{r5['mean']:>9.2f}{r5['win']:>7.1f}%{r20['mean']:>9.2f}{r20['win']:>7.1f}%"
                  f"{rec['res20']:>10.2f}")
    print(f"\n完成，耗时 {time.time() - t0:.0f}s；结果 {OUT}")


if __name__ == "__main__":
    main()
