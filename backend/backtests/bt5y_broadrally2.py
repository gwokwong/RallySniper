"""普涨日研究第二轮：放宽样本、相似日匹配、策略侧验证。

1) 宽口径普涨日（up_ratio>=0.75 且 med_pct>=1.5）提高样本量，验证科技领涨 / 量能 / 位置三条规律是否稳定；
2) 对连续性做单调性检验：tech_lead 与次日「缺口 - 日内」的关系，看是否随科技强度单调恶化；
3) 相似日匹配：按 (tech_lead, pos60, 当日指数涨幅, 量能倍数, 前一日指数涨幅) 标准化距离，找与给定特征最像的历史日；
4) 策略侧：把 factor_base 的信号按「信号日是否普涨 / 是否普涨次日」分组，比较 r_s 与胜率。

输出 backend/backtests/bt5y/broadrally2.json 及控制台表格。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
BT = BASE / "backtests" / "bt5y"


def stat(d: pd.DataFrame) -> dict:
    if d.empty:
        return {}
    def s(col: str) -> dict:
        v = d[col].dropna()
        if v.empty:
            return {}
        return {"n": int(len(v)), "mean": round(float(v.mean()), 2),
                "win": round(float((v > 0).mean() * 100), 1)}
    return {"n": int(len(d)), "f1": s("idx_f1"), "f3": s("idx_f3"), "f5": s("idx_f5"),
            "f10": s("idx_f10"), "med1": s("med_f1"), "med5": s("med_f5"),
            "gap": s("idx_next_open_gap"), "intra": s("idx_next_intraday"),
            "up1": round(float(d["up_f1"].dropna().mean() * 100), 1) if d["up_f1"].notna().any() else None,
            "fade": round(float(((d["idx_next_open_gap"] > 0.5) & (d["idx_next_intraday"] < 0)).mean() * 100), 1)
            if d["idx_next_open_gap"].notna().any() else None}


def line(lab: str, d: dict) -> str:
    if not d:
        return f"{lab:26s} 无样本"
    return (f"{lab:26s} n={d['n']:3d} | 指数 T+1 {d['f1'].get('mean')}%/{d['f1'].get('win')}% "
            f"T+3 {d['f3'].get('mean')}% T+5 {d['f5'].get('mean')}%/{d['f5'].get('win')}% | "
            f"中位股 T+1 {d['med1'].get('mean')}%/胜{d['med1'].get('win')}% T+5 {d['med5'].get('mean')}% | "
            f"缺口 {d['gap'].get('mean')}% 日内 {d['intra'].get('mean')}% 低走率 {d['fade']}% | 次日涨家 {d['up1']}%")


def main() -> None:
    m = pd.read_csv(BT / "market_daily.csv")
    m["amt_ratio"] = m["amount_yi"] / m["amount_yi"].rolling(20).mean()
    m["idx_prev"] = m["idx_pct"].shift(1)
    m["r2"] = m["idx_pct"] + m["idx_prev"]
    for k in (1, 3, 5, 10):
        m[f"idx_f{k}"] = (m["idx_close"].shift(-k) / m["idx_close"] - 1) * 100
        m[f"med_f{k}"] = m["med_pct"].shift(-k)
    m["up_f1"] = m["up_ratio"].shift(-1)
    m["idx_next_open_gap"] = (m["idx_open"].shift(-1) / m["idx_close"] - 1) * 100
    m["idx_next_intraday"] = ((m["idx_close"].shift(-1) / m["idx_open"].shift(-1)) - 1) * 100

    h = m[(m["date"] >= "2021-12-01") & m["idx_f1"].notna()].copy()
    res: dict = {}

    # ---- 1) 宽口径 ----
    loose = h[(h["up_ratio"] >= 0.75) & (h["med_pct"] >= 1.5)].copy()
    res["loose_all"] = stat(loose)
    print("【宽口径普涨日】")
    print(line("全部", res["loose_all"]), flush=True)

    bands = []
    for lo, hi, lab in [(-99, 0.5, "科技不强 <0.5"), (0.5, 1.5, "0.5~1.5"),
                        (1.5, 2.5, "1.5~2.5"), (2.5, 4.0, "2.5~4.0"), (4.0, 99, ">4.0")]:
        sub = loose[(loose["tech_lead"] >= lo) & (loose["tech_lead"] < hi)]
        b = {"label": lab, **stat(sub)}
        bands.append(b)
        print(line(lab, b), flush=True)
    res["loose_tech_bands"] = bands

    vbands = []
    for lo, hi, lab in [(0, 1.0, "缩量<1.0"), (1.0, 1.2, "平量1.0~1.2"),
                        (1.2, 1.4, "放量1.2~1.4"), (1.4, 99, "剧烈>1.4")]:
        sub = loose[(loose["amt_ratio"] >= lo) & (loose["amt_ratio"] < hi)]
        b = {"label": lab, **stat(sub)}
        vbands.append(b)
        print(line(lab, b), flush=True)
    res["loose_vol_bands"] = vbands

    # ---- 2) 单调性：科技强度分位 vs 次日高开低走 ----
    corr = {}
    if len(loose) > 10:
        corr["tech_vs_fade"] = round(float(loose["tech_lead"].corr(loose["idx_next_intraday"])), 3)
        corr["tech_vs_gap"] = round(float(loose["tech_lead"].corr(loose["idx_next_open_gap"])), 3)
        corr["amt_vs_fade"] = round(float(loose["amt_ratio"].corr(loose["idx_next_intraday"])), 3)
        corr["pos_vs_f5"] = round(float(loose["idx_pos60"].corr(loose["idx_f5"])), 3)
        corr["med_vs_f1"] = round(float(loose["med_pct"].corr(loose["idx_f1"])), 3)
    res["corr"] = corr
    print("\n【相关】", corr, flush=True)

    # ---- 3) 相似日匹配（以今日盘中特征为锚）----
    # 今日：tech_lead≈2.5、pos60≈-8%、当日指数 +1.35%、量能≈1.6、前一日 +3.73%
    anchor = {"tech_lead": 2.5, "pos60": -8.0, "idx_pct": 1.35, "amt_ratio": 1.6, "idx_prev": 3.73}
    feats = h[["date", "tech_lead", "idx_pos60", "idx_pct", "amt_ratio", "idx_prev",
               "idx_f1", "idx_f3", "idx_f5", "med_f1", "up_ratio", "med_pct", "lu_n"]].copy()
    feats["pos60"] = feats["idx_pos60"] * 100
    for k, w in [("tech_lead", 1.0), ("pos60", 1.0), ("idx_pct", 0.6), ("amt_ratio", 0.8), ("idx_prev", 0.6)]:
        sd = feats[k].std()
        feats[f"z_{k}"] = (feats[k] - anchor[k]) / (sd if sd else 1) * w
    feats["dist"] = np.sqrt(sum(feats[f"z_{k}"] ** 2 for k in ("tech_lead", "pos60", "idx_pct", "amt_ratio", "idx_prev")))
    near = feats[feats["up_ratio"] >= 0.75].nsmallest(10, "dist")
    res["similar"] = near.round(2).to_dict("records")
    print("\n【相似日 Top10】")
    print(near[["date", "dist", "tech_lead", "pos60", "idx_pct", "amt_ratio", "idx_prev",
                "med_pct", "lu_n", "idx_f1", "idx_f3", "idx_f5"]].round(2).to_string(index=False), flush=True)

    # ---- 4) 策略侧 ----
    fb = pd.read_csv(BT / "factor_base.csv")
    fb = fb[["date", "code", "strategy", "r_s", "r_m"]].copy()
    fb["date"] = fb["date"].astype(str)
    fb = fb[fb["r_s"].notna()]
    # 交易日序列，用于定位次日
    cal = sorted(m["date"].tolist())
    nxt = {cal[i]: cal[i + 1] for i in range(len(cal) - 1)}
    broad_set = set(h[(h["up_ratio"] >= 0.80) & (h["med_pct"] >= 2.0)]["date"])
    broad_next_set = {nxt[d] for d in broad_set if d in nxt}
    fb["is_broad"] = fb["date"].isin(broad_set)
    fb["is_broad_next"] = fb["date"].isin(broad_next_set)

    def grp(d: pd.DataFrame) -> dict:
        if d.empty:
            return {}
        return {"n": int(len(d)), "mean": round(float(d["r_s"].mean()), 2),
                "median": round(float(d["r_s"].median()), 2),
                "win": round(float((d["r_s"] > 0).mean() * 100), 1),
                "p10": round(float(d["r_s"].quantile(0.1)), 2),
                "r_m": round(float(d["r_m"].mean()), 2) if d["r_m"].notna().any() else None}

    strat = {}
    for name, sub in [("全样本", fb), ("普涨日买入", fb[fb.is_broad]), ("普涨次日买入", fb[fb.is_broad_next]),
                      ("平时", fb[~fb.is_broad & ~fb.is_broad_next])]:
        strat[name] = grp(sub)
    by_strategy = {}
    for s in fb["strategy"].dropna().unique():
        d = fb[fb["strategy"] == s]
        by_strategy[s] = {"all": grp(d), "broad": grp(d[d.is_broad]), "broad_next": grp(d[d.is_broad_next])}
    res["strategy"] = {"overall": strat, "by_strategy": by_strategy}

    print("\n【策略侧：信号日口径】")
    for k, v in strat.items():
        if v:
            print(f"  {k:12s} n={v['n']:6d} 均值 {v['mean']}% 中位 {v['median']}% 胜率 {v['win']}% P10 {v['p10']}%")
    print("\n【分战法】")
    for s, v in by_strategy.items():
        a, b, c = v["all"], v["broad"], v["broad_next"]
        if not a:
            continue
        print(f"  {s:8s} 全 n={a['n']:5d} {a['mean']}%/{a['win']}% | 普涨日 n={b.get('n', 0):4d} "
              f"{b.get('mean')}%/{b.get('win')}% | 普涨次日 n={c.get('n', 0):4d} {c.get('mean')}%/{c.get('win')}%")

    (BT / "broadrally2.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n写入 broadrally2.json", flush=True)


if __name__ == "__main__":
    main()
