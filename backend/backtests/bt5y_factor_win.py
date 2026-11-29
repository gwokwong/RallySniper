"""买入端「提高胜率」因子体检（建立在 5 年 signals.csv 之上）。

做四件事：
1) 单因子 AUC（区分赢/亏的能力）+ 分桶胜率，看形状而非只看均值
2) 训练段（2021-12~2024-12）/ 验证段（2025-01~2026-11）方向是否一致——只保留两段同向的因子
3) 对候选因子做阈值扫描，按「笔数≥300 且两段同向」筛出可落地阈值
4) 组合过滤对现行配置（点火+炸板+动量）的边际效果 + 逐年稳定性

用法：.venv/bin/python -m backtests.bt5y_factor_win
输出：控制台排行 + reports/bt5y_factor_win_20261130.html
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import mainwave as mw  # noqa: E402
from backtests.bt5y_engine import BASE, KDIR, OUTDIR, TH_MAP, board_of, log  # noqa: E402
from backtests.bt5y_report import CSS, fmt_num, fmt_pct, summarize, table  # noqa: E402

TRAIN_END = "2024-12-31"
REPORT = BASE.parent / "reports" / "bt5y_factor_win_20261130.html"

# 特征中文名与方向解释
FEATURES = {
    "pct": "反包日涨幅(%)",
    "vr": "量比(当日量/前5日均量)",
    "turnover": "换手率(%)",
    "g3": "近3日累计涨幅(%)",
    "g5": "近5日累计涨幅(%)",
    "g10": "近10日累计涨幅(%)",
    "g20": "近20日累计涨幅(%)",
    "dist20h": "距20日高点(%)",
    "dist60h": "距60日高点(%)",
    "ma10_gap": "距MA10(%)",
    "ma20_gap": "距MA20(%)",
    "upper_shadow": "上影线占比(%)",
    "close_pos": "收盘位置(0=最低,100=最高)",
    "amp": "当日振幅(%)",
    "gap_open": "开盘跳空(%)",
    "vr20": "当日量/20日均量",
    "amount_yi": "成交额(亿)",
    "price": "股价(元)",
    "days_since_board": "最近封板距今天数",
    "streak": "封板连板数",
    "n_zt": "当日全市场涨停家数",
    "premium": "昨日涨停股今日溢价中位数(%)",
    "bomb_rate_prev": "昨日炸板率(%)",
    "mom5_prev": "等权市场5日动量(%)",
    "max_streak_prev": "昨日最高连板",
    "regime_slope": "指数MA20五日斜率(%)",
}


def auc(x: pd.Series, y: pd.Series) -> float:
    """赢/亏的区分度（0.5=无区分，>0.5 表示值越大越容易赢）。"""
    d = pd.DataFrame({"x": x, "y": y}).dropna()
    if d.empty or d["y"].nunique() < 2:
        return float("nan")
    d = d.reset_index(drop=True)
    r = d["x"].rank()
    pos = d["y"].astype(bool)
    npos = int(pos.sum())
    nneg = len(d) - npos
    if npos == 0 or nneg == 0:
        return float("nan")
    return float((r[pos].sum() - npos * (npos + 1) / 2) / (npos * nneg))


def ic(x: pd.Series, y: pd.Series) -> float:
    d = pd.DataFrame({"x": x, "y": y}).dropna()
    if len(d) < 30:
        return float("nan")
    return float(d["x"].rank().corr(d["y"].rank()))


def add_extra_features(base: pd.DataFrame) -> pd.DataFrame:
    """从日线补算信号表里没有的形态特征。"""
    codes = sorted(set(base["code"].astype(str)))
    rows = []
    for code in codes:
        p = KDIR / f"{code}.csv"
        if not p.exists():
            continue
        try:
            ind = mw._indicators(pd.read_csv(p), code, code)
        except Exception:  # noqa: BLE001
            continue
        close = ind["close"].to_numpy(np.float64)
        open_ = ind["open"].to_numpy(np.float64)
        high = ind["high"].to_numpy(np.float64)
        low = ind["low"].to_numpy(np.float64)
        vol = ind["volume"].to_numpy(np.float64)
        ds_ = [str(x)[:10] for x in ind["date"].tolist()]
        pos = {d: i for i, d in enumerate(ds_)}
        for d in base.loc[base["code"].astype(str) == code, "date"].astype(str).str[:10].unique():
            i = pos.get(d)
            if i is None or i < 61:
                continue
            rng = high[i] - low[i]
            rows.append({
                "code": code, "date": d,
                "close_pos": round(float((close[i] - low[i]) / rng * 100), 1) if rng > 0 else 50.0,
                "amp": round(float(rng / close[i - 1] * 100), 2) if close[i - 1] > 0 else np.nan,
                "gap_open": round(float((open_[i] / close[i - 1] - 1) * 100), 2) if close[i - 1] > 0 else np.nan,
                "dist60h": round(float((close[i] / np.max(high[i - 59:i + 1]) - 1) * 100), 2),
                "vr20": round(float(vol[i] / np.mean(vol[i - 20:i])), 2) if np.mean(vol[i - 20:i]) > 0 else np.nan,
                "g3": round(float((close[i] / close[i - 3] - 1) * 100), 2) if i >= 3 else np.nan,
            })
    ex = pd.DataFrame(rows)
    base = base.copy()
    base["d10"] = base["date"].astype(str).str[:10]
    return base.merge(ex, left_on=["code", "d10"], right_on=["code", "date"], how="left", suffixes=("", "_x"))


def bucket_table(df: pd.DataFrame, feat: str, edges: list[float], labels: list[str]) -> list[list[str]]:
    rows = []
    for lab, (lo, hi) in zip(labels, zip(edges[:-1], edges[1:])):
        g = df[(df[feat] >= lo) & (df[feat] < hi)]
        if len(g) < 20:
            rows.append([lab, str(len(g)), "—", "—", "—", "—"])
            continue
        st = summarize(g, "r_s")
        rows.append([lab, str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]),
                     fmt_num(st["pf"], 2), f"{st['pnl']:+,.0f}"])
    return rows


def main() -> None:
    log("装载信号…")
    df = pd.read_csv(OUTDIR / "signals.csv", encoding="utf-8-sig",
                     dtype={"code": str, "name": str})
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["date"] = pd.to_datetime(df["date"])
    df = df[df["hold_s"] > 0].copy()
    df["year"] = df["date"].dt.year.astype(str)
    prem = pd.to_numeric(df["premium"], errors="coerce")
    bomb = pd.to_numeric(df["bomb_rate_prev"], errors="coerce")
    mom = pd.to_numeric(df["mom5_prev"], errors="coerce")
    df["gate_all"] = (prem >= 3) & (bomb.fillna(0) <= 45) & ~((mom >= -5) & (mom < 0))

    base = df[(df["strategy"] == "洗盘反包") & (df["board"] == "main")
              & (df["price"] <= 100) & (~df["vp_skip"].astype(bool))].copy()
    log(f"样本 {len(base)} 笔（现行闸门 {int(base['gate_all'].sum())}）")
    base = add_extra_features(base)
    log(f"补算形态特征后 {len(base)} 行，缺失 close_pos {int(base['close_pos'].isna().sum())}")

    train = base[base["date"] <= TRAIN_END]
    valid = base[base["date"] > TRAIN_END]
    log(f"训练段 {len(train)} 笔 / 验证段 {len(valid)} 笔")

    # ---------- 单因子 AUC ----------
    rank_rows = []
    for f, cn in FEATURES.items():
        if f not in base.columns:
            continue
        a1 = auc(train[f], (train["r_s"] > 0).astype(int))
        a2 = auc(valid[f], (valid["r_s"] > 0).astype(int))
        i1 = ic(train[f], train["r_s"])
        i2 = ic(valid[f], valid["r_s"])
        if not np.isfinite(a1) or not np.isfinite(a2):
            continue
        same = (a1 - 0.5) * (a2 - 0.5) > 0
        rank_rows.append({"feat": f, "cn": cn, "auc_tr": a1, "auc_va": a2,
                          "ic_tr": i1, "ic_va": i2, "same": same,
                          "score": abs(a1 - 0.5) + abs(a2 - 0.5)})
    rk = pd.DataFrame(rank_rows).sort_values("score", ascending=False)

    print()
    print("=" * 92)
    print("单因子区分度排行（AUC：0.5=无区分；两段同向才是真信号）")
    print("=" * 92)
    print(f"{'因子':28s}{'训练AUC':>9s}{'验证AUC':>9s}{'训练IC':>9s}{'验证IC':>9s}  同向")
    for r in rk.itertuples():
        print(f"{r.cn:28s}{r.auc_tr:9.3f}{r.auc_va:9.3f}{r.ic_tr:+9.3f}{r.ic_va:+9.3f}  {'✓' if r.same else '✗'}")

    # ---------- 分桶 ----------
    BUCKETS = {
        "pct": ([0, 2, 4, 6, 8, 10, 12, 30], ["0~2%", "2~4%", "4~6%", "6~8%", "8~10%", "10~12%", "≥12%"]),
        "vr": ([0, 1, 1.5, 2, 2.5, 3, 4, 6, 50], ["&lt;1", "1~1.5", "1.5~2", "2~2.5", "2.5~3", "3~4", "4~6", "≥6"]),
        "turnover": ([0, 3, 5, 8, 12, 18, 25, 200], ["&lt;3%", "3~5%", "5~8%", "8~12%", "12~18%", "18~25%", "≥25%"]),
        "g5": ([-50, -8, -4, 0, 4, 8, 15, 200], ["&lt;-8%", "-8~-4%", "-4~0%", "0~4%", "4~8%", "8~15%", "≥15%"]),
        "dist20h": ([-100, -25, -15, -8, -4, -1, 1], ["&lt;-25%", "-25~-15%", "-15~-8%", "-8~-4%", "-4~-1%", "≥-1%"]),
        "dist60h": ([-100, -40, -25, -15, -8, -3, 1], ["&lt;-40%", "-40~-25%", "-25~-15%", "-15~-8%", "-8~-3%", "≥-3%"]),
        "upper_shadow": ([0, 5, 10, 20, 30, 45, 101], ["&lt;5%", "5~10%", "10~20%", "20~30%", "30~45%", "≥45%"]),
        "close_pos": ([0, 20, 40, 60, 75, 90, 101], ["&lt;20", "20~40", "40~60", "60~75", "75~90", "≥90"]),
        "amp": ([0, 4, 6, 8, 10, 13, 40], ["&lt;4%", "4~6%", "6~8%", "8~10%", "10~13%", "≥13%"]),
        "gap_open": ([-30, -2, -0.5, 0.5, 2, 4, 30], ["&lt;-2%", "-2~-0.5%", "-0.5~0.5%", "0.5~2%", "2~4%", "≥4%"]),
        "vr20": ([0, 1, 1.5, 2, 3, 4, 6, 50], ["&lt;1", "1~1.5", "1.5~2", "2~3", "3~4", "4~6", "≥6"]),
        "amount_yi": ([0, 1, 2, 4, 8, 15, 1000], ["&lt;1亿", "1~2亿", "2~4亿", "4~8亿", "8~15亿", "≥15亿"]),
        "days_since_board": ([0, 1, 2, 3, 4, 6, 20], ["当日", "1日", "2日", "3日", "4~5日", "≥6日"]),
        "streak": ([0, 1, 2, 3, 10], ["无", "首板", "2连板", "≥3连板"]),
        "n_zt": ([0, 30, 50, 70, 100, 1000], ["&lt;30", "30~50", "50~70", "70~100", "≥100"]),
        "ma10_gap": ([-30, -2, 0, 2, 5, 9, 50], ["&lt;-2%", "-2~0%", "0~2%", "2~5%", "5~9%", "≥9%"]),
    }
    sec_bucket = []
    for f, (edges, labels) in BUCKETS.items():
        if f not in base.columns:
            continue
        rows = bucket_table(base, f, edges, labels)
        sec_bucket.append(f"<h3>{FEATURES.get(f, f)}</h3>")
        sec_bucket.append(table(rows, ["分桶", "笔数", "胜率", "平均收益", "盈亏比", "累计盈亏"]))

    # ---------- 阈值扫描（两段同向、笔数够） ----------
    CANDIDATES = [
        ("pct", ">=", [2, 3, 4, 5, 6, 7], "反包日涨幅 ≥ x%"),
        ("pct", "<=", [7, 8, 9, 10, 12], "反包日涨幅 ≤ x%"),
        ("vr", ">=", [1.2, 1.5, 2, 2.5, 3], "量比 ≥ x"),
        ("vr", "<=", [2.5, 3, 4, 5, 6], "量比 ≤ x"),
        ("turnover", ">=", [2, 3, 5, 8], "换手 ≥ x%"),
        ("turnover", "<=", [8, 10, 12, 15, 20], "换手 ≤ x%"),
        ("g5", "<=", [-4, -2, 0, 2, 4, 8], "近5日涨幅 ≤ x%"),
        ("g5", ">=", [-10, -8, -5], "近5日涨幅 ≥ x%"),
        ("g20", "<=", [0, 5, 10, 20], "近20日涨幅 ≤ x%"),
        ("dist20h", "<=", [-15, -10, -6, -4, -2], "距20日高 ≤ x%"),
        ("dist60h", "<=", [-25, -18, -12, -8], "距60日高 ≤ x%"),
        ("upper_shadow", "<=", [10, 15, 20, 30], "上影线占比 ≤ x%"),
        ("close_pos", ">=", [30, 45, 55, 65, 75], "收盘位置 ≥ x"),
        ("amp", "<=", [6, 8, 9, 10, 12], "振幅 ≤ x%"),
        ("gap_open", "<=", [0, 1, 2], "开盘跳空 ≤ x%"),
        ("vr20", "<=", [2, 3, 4, 5], "量/20日均量 ≤ x"),
        ("amount_yi", ">=", [1, 2, 3, 5], "成交额 ≥ x 亿"),
        ("days_since_board", "<=", [1, 2, 3, 4, 5], "封板距今 ≤ x 日"),
        ("days_since_board", ">=", [2, 3, 4], "封板距今 ≥ x 日"),
        ("n_zt", ">=", [40, 50, 60, 80], "涨停家数 ≥ x"),
        ("streak", ">=", [2], "连板数 ≥ 2"),
        ("ma10_gap", "<=", [3, 5, 7, 9], "距MA10 ≤ x%"),
    ]
    cand_rows = []
    for feat, op, ths, desc in CANDIDATES:
        for th in ths:
            m_tr = train[feat] >= th if op == ">=" else train[feat] <= th
            m_va = valid[feat] >= th if op == ">=" else valid[feat] <= th
            gtr, gva = train[m_tr], valid[m_va]
            if len(gtr) < 250 or len(gva) < 100:
                continue
            s_tr, s_va = summarize(gtr, "r_s"), summarize(gva, "r_s")
            base_tr, base_va = summarize(train, "r_s"), summarize(valid, "r_s")
            lift_tr = s_tr["win"] - base_tr["win"]
            lift_va = s_va["win"] - base_va["win"]
            cand_rows.append({
                "desc": desc.replace("x", f"{th:g}"), "feat": feat, "op": op, "th": th,
                "n_tr": s_tr["n"], "win_tr": s_tr["win"], "avg_tr": s_tr["avg"],
                "n_va": s_va["n"], "win_va": s_va["win"], "avg_va": s_va["avg"],
                "lift_tr": lift_tr, "lift_va": lift_va,
                "keep": (len(gtr) + len(gva)) / len(base),
                "ok": lift_tr > 0 and lift_va > 0,
            })
    cd = pd.DataFrame(cand_rows)
    cd = cd[cd["ok"]].sort_values(["lift_va", "lift_tr"], ascending=False)

    print()
    print("=" * 108)
    print("可落地阈值（训练段与验证段胜率同时提升；按验证段提升排序）")
    print("=" * 108)
    print(f"{'规则':26s}{'训练笔数':>8s}{'训练胜率':>9s}{'验证笔数':>8s}{'验证胜率':>9s}{'训练提升':>9s}{'验证提升':>9s}{'保留':>7s}")
    for r in cd.head(24).itertuples():
        print(f"{r.desc:26s}{r.n_tr:8d}{r.win_tr:8.1f}%{r.n_va:8d}{r.win_va:8.1f}%"
              f"{r.lift_tr:+8.1f}pp{r.lift_va:+8.1f}pp{r.keep * 100:6.0f}%")

    # ---------- 组合过滤 ----------
    def apply(sub: pd.DataFrame, rules: list[tuple[str, str, float]]) -> pd.DataFrame:
        m = pd.Series(True, index=sub.index)
        for feat, op, th in rules:
            m &= (sub[feat] >= th) if op == ">=" else (sub[feat] <= th)
        return sub[m]

    combos = {
        "F1 反包日涨幅 3~9%": [("pct", ">=", 3), ("pct", "<=", 9)],
        "F2 量比 1.2~4": [("vr", ">=", 1.2), ("vr", "<=", 4)],
        "F3 近5日涨幅 ≤4%": [("g5", "<=", 4)],
        "F4 距20日高 ≤-4%": [("dist20h", "<=", -4)],
        "F5 收盘位置 ≥45": [("close_pos", ">=", 45)],
        "F6 上影线 ≤20%": [("upper_shadow", "<=", 20)],
        "F7 封板距今 ≤5日": [("days_since_board", "<=", 5)],
        "F1+F3": [("pct", ">=", 3), ("pct", "<=", 9), ("g5", "<=", 4)],
        "F1+F4": [("pct", ">=", 3), ("pct", "<=", 9), ("dist20h", "<=", -4)],
        "F1+F5": [("pct", ">=", 3), ("pct", "<=", 9), ("close_pos", ">=", 45)],
        "F3+F4": [("g5", "<=", 4), ("dist20h", "<=", -4)],
        "F1+F3+F4": [("pct", ">=", 3), ("pct", "<=", 9), ("g5", "<=", 4), ("dist20h", "<=", -4)],
        "F1+F3+F5": [("pct", ">=", 3), ("pct", "<=", 9), ("g5", "<=", 4), ("close_pos", ">=", 45)],
    }
    cur = base[base["gate_all"]]
    combo_rows = []
    for name, rules in combos.items():
        g = apply(base, rules)
        gc = apply(cur, rules)
        s, sc = summarize(g, "r_s"), summarize(gc, "r_s")
        combo_rows.append([name, str(s["n"]), f"{s['win']:.1f}%", fmt_pct(s["avg"]), fmt_num(s["pf"], 2),
                           f"{s['pnl']:+,.0f}", str(sc["n"]), f"{sc['win']:.1f}%",
                           fmt_pct(sc["avg"]) if sc.get("n") else "—",
                           fmt_num(sc["pf"], 2) if sc.get("n") else "—"])
    combo_rows.insert(0, ["（对照）不过滤", str(len(base)), f"{summarize(base, 'r_s')['win']:.1f}%",
                          fmt_pct(summarize(base, "r_s")["avg"]), fmt_num(summarize(base, "r_s")["pf"], 2),
                          f"{summarize(base, 'r_s')['pnl']:+,.0f}", str(len(cur)),
                          f"{summarize(cur, 'r_s')['win']:.1f}%", fmt_pct(summarize(cur, "r_s")["avg"]),
                          fmt_num(summarize(cur, "r_s")["pf"], 2)])

    print()
    print("=" * 120)
    print("组合过滤效果（左：全样本 9431 笔；右：仅叠加在现行闸门口径上）")
    print("=" * 120)
    for r in combo_rows:
        print(f"{r[0]:16s} {r[1]:>5s} {r[2]:>7s} {r[3]:>8s} {r[4]:>6s} {r[5]:>10s}   |  {r[6]:>4s} {r[7]:>7s} {r[8]:>8s}")

    # ---------- 逐年稳定性（最强组合） ----------
    best_name = "F3+F4"
    best_rules = combos[best_name]
    year_rows = []
    for y, g in base.groupby("year"):
        if len(g) < 30:
            continue
        a = summarize(g, "r_s")
        b = summarize(apply(g, best_rules), "r_s")
        if not b.get("n"):
            continue
        year_rows.append([y, str(a["n"]), f"{a['win']:.1f}%", fmt_pct(a["avg"]),
                          str(b["n"]), f"{b['win']:.1f}%", fmt_pct(b["avg"]),
                          fmt_pct(b["win"] - a["win"])])

    # 导出带形态特征的样本，便于后续手工切片
    base.to_csv(OUTDIR / "factor_base.csv", index=False, encoding="utf-8-sig")

    # ---------- HTML ----------
    h = [f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
         f"<title>买入端胜率因子体检</title><style>{CSS}</style></head><body>"]
    h.append("<h1>RallySniper · 买入端胜率因子体检（5 年样本）</h1>")
    h.append(f"<p class='small'>样本：洗盘反包 / 主板 / ≤100 元 / 剔除四象限 C1，共 {len(base)} 笔"
             f"（其中通过现行闸门 {len(cur)} 笔）；训练段 2021-12~2024-12（{len(train)} 笔）、"
             f"验证段 2025-01~2026-11（{len(valid)} 笔）。收益=现行 6 通道卖出首确认，未计费用。</p>")
    h.append("<div class='note'><b>怎么读</b>：AUC 0.5=该指标对「赢/亏」毫无区分力，"
             "0.55 以上才算弱有效；单看全样本容易过拟合，所以每个指标同时给出训练段与验证段，"
             "只有两段同向（都 &gt;0.5 或都 &lt;0.5）才进入候选。分桶表看的是形状："
             "很多指标是「中间好、两头差」的倒 U 型，卡单边阈值会误杀。</div>")
    h.append("<h2>一、单因子区分度排行（训练/验证两段）</h2>")
    rows = []
    for r in rk.itertuples():
        rows.append([r.cn, f"{r.auc_tr:.3f}", f"{r.auc_va:.3f}", f"{r.ic_tr:+.3f}", f"{r.ic_va:+.3f}",
                     "✓ 同向" if r.same else "✗ 反向"])
    h.append(table(rows, ["因子", "训练AUC", "验证AUC", "训练IC", "验证IC", "结论"]))
    h.append("<h2>二、分桶胜率（全样本）</h2>")
    h.extend(sec_bucket)
    h.append("<h2>三、可落地阈值扫描（两段同时提升）</h2>")
    rows = []
    for r in cd.head(30).itertuples():
        rows.append([r.desc, str(r.n_tr), f"{r.win_tr:.1f}%", f"{r.lift_tr:+.1f}pp",
                     str(r.n_va), f"{r.win_va:.1f}%", f"{r.lift_va:+.1f}pp", f"{r.keep * 100:.0f}%"])
    h.append(table(rows, ["规则", "训练笔数", "训练胜率", "训练提升", "验证笔数", "验证胜率", "验证提升", "保留笔数"]))
    h.append("<h2>四、组合过滤：全样本 vs 叠加在现行闸门之上</h2>")
    h.append(table(combo_rows, ["组合", "笔数", "胜率", "平均", "盈亏比", "累计", "闸门内笔数", "闸门内胜率", "闸门内平均", "闸门内盈亏比"]))
    h.append(f"<h2>五、逐年稳定性（{best_name}）</h2>")
    h.append(table(year_rows, ["年份", "原笔数", "原胜率", "原平均", "过滤后笔数", "过滤后胜率", "过滤后平均", "胜率变化"]))
    h.append("<div class='warn'><b>风险提示</b>：以上阈值都是在同一份 5 年数据上挑出来的，"
             "即使做了训练/验证分段，仍存在选择偏差（我试了约 90 个阈值组合，纯随机也会有若干个「两段都提升」）。"
             "落地建议一次只加 1 条、且优先选「形状单调、机理讲得通」的，加完用下一段新数据复核，"
             "不要一次性把胜率最高的五条全打开——那是把过拟合直接搬到实盘。</div>")
    h.append("</body></html>")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(h), encoding="utf-8")
    log(f"报告 -> {REPORT}")


if __name__ == "__main__":
    main()
