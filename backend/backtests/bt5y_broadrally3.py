"""普涨日研究第三轮：区分事件性质（急跌反弹 vs 上涨中继）+ 次日开盘兑现检验。

1) 事件性质分档：用「事件前 5 日 / 20 日（都不含当日）」的指数涨跌幅，把普涨日分成
   急跌反弹 / 低位修复 / 上涨中继 / 高位加速，比较后续路径；
2) 次日开盘兑现：对「普涨日收盘买入」的洗盘反包信号，取次一交易日开盘价，
   和策略卖出通道实际收益对比——检验"次日高开就先卖"是否优于等卖出信号；
3) 按次日开盘涨幅分档给条件胜率。

输出 backend/backtests/bt5y/broadrally3.json
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
BT = BASE / "backtests" / "bt5y"
K5 = BASE / "data" / "kline_cache_5y"


def stat(d: pd.DataFrame) -> dict:
    if d.empty:
        return {}
    def s(c: str) -> dict:
        v = d[c].dropna()
        if v.empty:
            return {}
        return {"n": int(len(v)), "mean": round(float(v.mean()), 2),
                "win": round(float((v > 0).mean() * 100), 1)}
    return {"n": int(len(d)), "f1": s("idx_f1"), "f3": s("idx_f3"), "f5": s("idx_f5"),
            "med1": s("med_f1"), "gap": s("idx_next_open_gap"), "intra": s("idx_next_intraday")}


def line(lab: str, d: dict) -> str:
    if not d:
        return f"{lab:28s} 无样本"
    return (f"{lab:28s} n={d['n']:3d} | T+1 {d['f1'].get('mean')}%/{d['f1'].get('win')}% "
            f"T+3 {d['f3'].get('mean')}% T+5 {d['f5'].get('mean')}% | 中位股T+1 {d['med1'].get('mean')}% "
            f"| 缺口 {d['gap'].get('mean')}% 日内 {d['intra'].get('mean')}%")


def main() -> None:
    m = pd.read_csv(BT / "market_daily.csv")
    m["idx_prev"] = m["idx_pct"].shift(1)
    m["prev5"] = (m["idx_close"].shift(1) / m["idx_close"].shift(6) - 1) * 100
    m["prev20"] = (m["idx_close"].shift(1) / m["idx_close"].shift(21) - 1) * 100
    m["amt_ratio"] = m["amount_yi"] / m["amount_yi"].rolling(20).mean()
    for k in (1, 3, 5):
        m[f"idx_f{k}"] = (m["idx_close"].shift(-k) / m["idx_close"] - 1) * 100
        m[f"med_f{k}"] = m["med_pct"].shift(-k)
    m["up_f1"] = m["up_ratio"].shift(-1)
    m["idx_next_open_gap"] = (m["idx_open"].shift(-1) / m["idx_close"] - 1) * 100
    m["idx_next_intraday"] = ((m["idx_close"].shift(-1) / m["idx_open"].shift(-1)) - 1) * 100

    h = m[(m["date"] >= "2021-12-01") & m["idx_f1"].notna()].copy()
    broad = h[(h["up_ratio"] >= 0.80) & (h["med_pct"] >= 2.0)].copy()
    res: dict = {}

    print("【按事件性质分档（46 个普涨日）】")
    tags = [
        ("急跌反弹 前20日<-5%", broad["prev20"] < -5),
        ("低位修复 -5%~0", (broad["prev20"] >= -5) & (broad["prev20"] < 0)),
        ("上涨中继 0~5%", (broad["prev20"] >= 0) & (broad["prev20"] < 5)),
        ("高位加速 >5%", broad["prev20"] >= 5),
    ]
    b = []
    for lab, cond in tags:
        d = stat(broad[cond])
        if d:
            d["label"] = lab
            b.append(d)
            print(line(lab, d), flush=True)
    res["nature"] = b

    print("\n【急跌反弹 内部再分：前5日跌幅】")
    b2 = []
    fast = broad[broad["prev20"] < -5]
    for lab, cond in [("前5日 <-3%（V型）", fast["prev5"] < -3),
                      ("前5日 -3%~0", (fast["prev5"] >= -3) & (fast["prev5"] < 0)),
                      ("前5日 >0（跌势中反抽）", fast["prev5"] >= 0)]:
        d = stat(fast[cond])
        if d:
            d["label"] = lab
            b2.append(d)
            print(line(lab, d), flush=True)
    res["fast_detail"] = b2

    print("\n【连涨两日 + 科技领涨（贴近今日）】")
    combos = {
        "连普涨2日": (broad.index.isin(broad.index) & broad["idx_prev"].gt(0)),
    }
    two = broad[broad["idx_prev"] >= 1.5]
    d = stat(two)
    if d:
        d["label"] = "前一日指数>=+1.5%"
        res["prev_up_big"] = d
        print(line("前一日指数>=+1.5%", d), flush=True)
    two2 = broad[(broad["idx_prev"] >= 1.5) & (broad["tech_lead"] >= 2.0)]
    d = stat(two2)
    if d:
        d["label"] = "前一日大涨+科技强>=2"
        res["prev_up_big_tech"] = d
        print(line("前一日大涨+科技强>=2", d), flush=True)
        print(two2[["date", "idx_pct", "tech_lead", "med_pct", "lu_n", "amt_ratio",
                    "idx_f1", "idx_f3", "idx_f5", "med_f1"]].round(2).to_string(index=False), flush=True)

    # ---------- 次日开盘兑现检验 ----------
    print("\n【次日开盘兑现检验：普涨日买入的洗盘反包信号】")
    fb = pd.read_csv(BT / "factor_base.csv", usecols=["date", "code", "strategy", "price", "r_s", "f1"])
    fb["date"] = fb["date"].astype(str)
    fb = fb[fb["r_s"].notna()].copy()
    broad_set = set(broad["date"])
    sub = fb[fb["date"].isin(broad_set)].copy()
    print(f"  普涨日信号 n={len(sub)}", flush=True)

    by_code = {c: g for c, g in sub.groupby("code")}
    rows = []
    for code, g in by_code.items():
        p = K5 / f"{code}.csv"
        if not p.exists():
            continue
        try:
            k = pd.read_csv(p, usecols=["date", "open", "close"])
        except Exception:  # noqa: BLE001
            continue
        k["date"] = k["date"].astype(str)
        k = k.set_index("date")
        for _, r in g.iterrows():
            idx = k.index
            if r["date"] not in idx:
                continue
            pos = idx.get_loc(r["date"])
            if isinstance(pos, slice) or pos + 1 >= len(idx):
                continue
            nxt = idx[pos + 1]
            buy = float(r["price"])
            o = float(k.iloc[pos + 1]["open"])
            c = float(k.iloc[pos + 1]["close"])
            rows.append({"date": r["date"], "code": code, "buy": buy,
                         "nopen": o, "nclose": c,
                         "r_open": (o / buy - 1) * 100,
                         "r_nclose": (c / buy - 1) * 100,
                         "r_strat": float(r["r_s"])})
    t = pd.DataFrame(rows)
    if not t.empty:
        def q(v: pd.Series) -> dict:
            v = v.dropna()
            return {"n": int(len(v)), "mean": round(float(v.mean()), 2),
                    "median": round(float(v.median()), 2),
                    "win": round(float((v > 0).mean() * 100), 1),
                    "p10": round(float(v.quantile(0.1)), 2)}
        res["t1_sell"] = {"next_open": q(t["r_open"]), "next_close": q(t["r_nclose"]),
                          "strategy": q(t["r_strat"]), "gap_open_pct": round(float((t["r_open"] > 0).mean() * 100), 1)}
        print(f"  次日开盘卖 均值 {res['t1_sell']['next_open']['mean']}% 中位 {res['t1_sell']['next_open']['median']}% "
              f"胜率 {res['t1_sell']['next_open']['win']}% | 次日收盘卖 {res['t1_sell']['next_close']['mean']}%/"
              f"{res['t1_sell']['next_close']['win']}% | 走卖出通道 {res['t1_sell']['strategy']['mean']}%/"
              f"{res['t1_sell']['strategy']['win']}%", flush=True)
        print(f"  次日高开比例 {res['t1_sell']['gap_open_pct']}%", flush=True)

        print("\n  按次日开盘涨幅分档（开盘即卖的条件期望）：")
        bins = []
        for lo, hi, lab in [(-99, -1, "低开<-1%"), (-1, 0, "低开-1~0"), (0, 1, "高开0~1%"),
                            (1, 3, "高开1~3%"), (3, 6, "高开3~6%"), (6, 99, "高开>6%")]:
            s2 = t[(t["r_open"] >= lo) & (t["r_open"] < hi)]
            if s2.empty:
                continue
            bins.append({"label": lab, "n": int(len(s2)),
                         "open_mean": round(float(s2["r_open"].mean()), 2),
                         "close_mean": round(float(s2["r_nclose"].mean()), 2),
                         "close_win": round(float((s2["r_nclose"] > 0).mean() * 100), 1),
                         "strat_mean": round(float(s2["r_strat"].mean()), 2)})
            print(f"    {lab:12s} n={len(s2):4d} 开盘均值 {bins[-1]['open_mean']}% "
                  f"当日收盘 {bins[-1]['close_mean']}% 收盘为正比例 {bins[-1]['close_win']}% "
                  f"走通道 {bins[-1]['strat_mean']}%")
        res["t1_gap_bins"] = bins

    (BT / "broadrally3.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n写入 broadrally3.json", flush=True)


if __name__ == "__main__":
    main()
