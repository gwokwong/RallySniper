"""排序权重体检（2026-11-30）：温和量 + 低位 到底该不该用来排信号顺序？

背景
----
「缩量涨停 vs 放量涨停」实证是按**涨停事件**做的（67,737 个涨停），结论是
量能 0.7~1.0 温和、位置越低，次日溢价越高。但实盘信号列表排序的对象是
**洗盘反包 / 强势续攻**，反包当日并不涨停，量能与位置的含义不完全一致。
所以不能直接把涨停事件的结论搬过来排信号顺序——这里用主回测的 43,585 条
真实信号，回查日线补齐 vprev / dist60h，看分档后真实收益（r_s：按卖出规则
实际成交）是否单调，以及「按权重重排后看前 30%」是否真的更好。

口径
----
- vprev   = 当日量 / 昨日量
- vr5     = 当日量 / 前 5 日均量（不含当日），等价于主回测的 vr 列
- dist60h = 收盘 / 前 60 日最高（不含当日） - 1，单位 %
- 收益    = r_s（策略卖出规则实际收益，含持有期），辅助看 f5（5 日）
- 只保留 hold_s > 0 的已平仓信号，与报告口径一致

输出
----
backtests/bt5y/rankweight_bins.csv
backtests/bt5y/rankweight_scores.csv
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
KDIR = HERE.parent / "data" / "kline_cache_5y"
OUT = HERE / "bt5y"
SIG = OUT / "signals.csv"
START = "2021-12-01"


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)


def load_feats() -> pd.DataFrame:
    """给每条信号补 vprev / vr5 / dist60h（严格用信号日之前的数据，无未来函数）。"""
    if not SIG.exists():
        log(f"缺少 {SIG}，先跑 bt5y_engine.py")
        sys.exit(1)
    sig = pd.read_csv(SIG, dtype={"code": str})
    sig = sig[sig["hold_s"].fillna(0) > 0].copy()
    log(f"信号 {len(sig)} 条（已平仓），股票 {sig['code'].nunique()} 只")

    rows: list[pd.DataFrame] = []
    files = {p.stem: p for p in KDIR.glob("*.csv")}
    miss, done = 0, 0
    for code, g in sig.groupby("code", sort=False):
        p = files.get(str(code).zfill(6))
        if p is None:
            miss += len(g)
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "high", "close", "volume"])
        except Exception:  # noqa: BLE001
            miss += len(g)
            continue
        v = df["volume"].to_numpy(np.float64)
        c = df["close"].to_numpy(np.float64)
        h = df["high"].to_numpy(np.float64)
        pos = {d: i for i, d in enumerate(df["date"].astype(str))}
        recs = []
        for _, r in g.iterrows():
            i = pos.get(str(r["date"]))
            if i is None or i < 61:
                miss += 1
                continue
            prev_v = v[i - 1]
            base5 = v[i - 5:i].mean()
            hh20 = h[i - 20:i].max()
            hh60 = h[i - 60:i].max()
            recs.append({
                "idx": r.name,
                "vprev": round(float(v[i] / prev_v), 3) if prev_v > 0 else np.nan,
                "vr5_calc": round(float(v[i] / base5), 3) if base5 > 0 else np.nan,
                "dist20h_calc": round(float((c[i] / hh20 - 1) * 100), 2) if hh20 > 0 else np.nan,
                "dist60h": round(float((c[i] / hh60 - 1) * 100), 2) if hh60 > 0 else np.nan,
            })
        if recs:
            rows.append(pd.DataFrame(recs))
        done += 1
        if done % 500 == 0:
            log(f"  已处理 {done} 只股票 / 累计特征 {sum(len(x) for x in rows)} 条")

    if not rows:
        log("没有匹配到任何行情，检查缓存目录")
        sys.exit(1)
    feat = pd.concat(rows, ignore_index=True).set_index("idx")
    out = sig.join(feat, how="inner")
    log(f"特征齐备 {len(out)} 条（缺失 {miss} 条）")
    return out


def bins_table(d: pd.DataFrame, col: str, bins: list[float], label: str) -> pd.DataFrame:
    x = d.dropna(subset=[col, "r_s"]).copy()
    x["_b"] = pd.cut(x[col], bins, right=False)
    g = x.groupby("_b", observed=True).apply(lambda s: pd.Series({
        "n": len(s),
        "胜率%": (s.r_s > 0).mean() * 100,
        "r_s均值%": s.r_s.mean(),
        "r_s中位%": s.r_s.median(),
        "盈亏比": (s.r_s[s.r_s > 0].mean() / max(1e-9, -s.r_s[s.r_s <= 0].mean()))
                  if (s.r_s <= 0).any() else np.nan,
        "f5均值%": s.f5.mean(),
        "持有天": s.hold_s.mean(),
    }), include_groups=False).reset_index()
    g.insert(0, "指标", label)
    g = g.rename(columns={"_b": "分档"})
    g["分档"] = g["分档"].astype(str)
    return g.round(2)


def score_of(d: pd.DataFrame, vol_lo: float, vol_hi: float,
             pos_bins: list[tuple[float, float]], strategy_neutral: bool = False) -> pd.Series:
    """与 app/market_scan._rank_profile 同一套打分逻辑（参数可扫）。"""
    vp = d["vprev"]
    lo_s = pd.Series(0.0, index=d.index)
    lo_s = lo_s.mask(vp < vol_lo, (1.0 - (vol_lo - vp) / 0.5).clip(lower=0))
    lo_s = lo_s.mask(vp > vol_hi, (1.0 - (vp - vol_hi) / 1.7).clip(lower=0))
    lo_s = lo_s.mask((vp >= vol_lo) & (vp <= vol_hi), 1.0)
    pos_s = pd.Series(np.nan, index=d.index)
    for hi, sc in pos_bins:
        pos_s = pos_s.mask(pos_s.isna() & (d["dist60h"] <= hi), sc)
    pos_s = pos_s.fillna(pos_bins[-1][1])
    if strategy_neutral:
        pos_s = pos_s.mask(d["strategy"] == "强势续攻", 0.5)
    return ((lo_s.fillna(0) * 0.5 + pos_s.fillna(0.5) * 0.5) * 100).round(0)


# 位置分档两版：粗版（初版落地）与细化版（在 -30% 断层处切开，实测前 10% 明显更好）
POS_COARSE = [(-20, 1.0), (-10, 0.8), (-5, 0.6), (0, 0.35), (999, 0.15)]
POS_FINE = [(-30, 1.0), (-20, 0.82), (-10, 0.66), (-5, 0.56), (0, 0.30), (999, 0.05)]


def concentration(d: pd.DataFrame, score: pd.Series, tag: str) -> dict:
    """排序权重的实际意义：按分数排序取前 20% / 30% 的收益，对比全样本。"""
    x = d.assign(_s=score).dropna(subset=["r_s"])
    out = {"方案": tag, "全样本n": len(x), "全样本r_s": round(x.r_s.mean(), 2),
           "全样本胜率": round((x.r_s > 0).mean() * 100, 1)}
    for pct in (0.1, 0.2, 0.3):
        k = max(1, int(len(x) * pct))
        top = x.nlargest(k, "_s")
        bot = x.nsmallest(k, "_s")
        out[f"前{int(pct*100)}%_n"] = k
        out[f"前{int(pct*100)}%_r_s"] = round(top.r_s.mean(), 2)
        out[f"前{int(pct*100)}%_胜率"] = round((top.r_s > 0).mean() * 100, 1)
        out[f"后{int(pct*100)}%_r_s"] = round(bot.r_s.mean(), 2)
        out[f"后{int(pct*100)}%_胜率"] = round((bot.r_s > 0).mean() * 100, 1)
    return out


def main() -> None:
    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    d = load_feats()
    d["vprev"] = pd.to_numeric(d["vprev"], errors="coerce")

    parts = [
        bins_table(d, "vprev", [0, 0.5, 0.7, 0.85, 1.0, 1.3, 1.6, 2.0, 3.0, 100], "vprev(量能/昨日)"),
        bins_table(d, "vr5_calc", [0, 0.8, 1.2, 1.8, 2.5, 3.5, 5.0, 100], "vr5(量能/前5均)"),
        bins_table(d, "dist60h", [-100, -30, -20, -15, -10, -5, -2, 0.01, 100], "dist60h(距60日高)"),
        bins_table(d, "dist20h_calc", [-100, -20, -12, -6, -2, 0.01, 100], "dist20h(距20日高)"),
    ]
    tbl = pd.concat(parts, ignore_index=True)
    tbl.to_csv(OUT / "rankweight_bins.csv", index=False, encoding="utf-8-sig")

    print("\n================ 分档体检（收益 = 按卖出规则实际成交 r_s）================")
    for lab, g in tbl.groupby("指标", sort=False):
        print(f"\n---- {lab} ----")
        print(g.drop(columns=["指标"]).to_string(index=False))

    # 分战法看：主战法洗盘反包 vs 强势续攻（反包是排序主战场）
    for st in ("洗盘反包", "强势续攻", "涨停回调"):
        s = d[d["strategy"] == st]
        if len(s) < 200:
            continue
        print(f"\n########## {st}（n={len(s)}，r_s均 {s.r_s.mean():+.2f}%）##########")
        for col, bins, lab in [
            ("vprev", [0, 0.5, 0.7, 0.85, 1.0, 1.3, 1.6, 2.0, 3.0, 100], "vprev"),
            ("dist60h", [-100, -30, -20, -15, -10, -5, -2, 0.01, 100], "dist60h"),
        ]:
            print(f"\n-- {lab}")
            print(bins_table(s, col, bins, lab).drop(columns=["指标"]).to_string(index=False))

    # 排序集中度：不同参数组合下，前 10/20/30% 是否比后 10% 好
    schemes: list[tuple[str, float, float, list[tuple[float, float]]]] = [
        ("A 0.7~1.0+粗位置(初版)", 0.7, 1.0, POS_COARSE),
        ("E 0.7~1.0+细化位置(当前落地)", 0.7, 1.0, POS_FINE),
        ("F 0.5~1.0+细化位置", 0.5, 1.0, POS_FINE),
        ("G 0.5峰单调+细化位置", 0.05, 0.5, POS_FINE),
    ]
    rows = []
    for scope in ("全部", "洗盘反包", "强势续攻"):
        x = d if scope == "全部" else d[d["strategy"] == scope]
        if len(x) < 200:
            continue
        for tag, lo, hi, pos in schemes:
            r = concentration(x, score_of(x, lo, hi, pos), tag)
            r["口径"] = scope
            rows.append(r)
        # 旧口径：按强度排序，作为对照（回测早已证伪"强度高分"）
        r = concentration(x, x["strength"].fillna(0), "D 只按强度(旧口径)")
        r["口径"] = scope
        rows.append(r)
    sc = pd.DataFrame(rows)
    sc = sc[["口径"] + [c for c in sc.columns if c != "口径"]]
    sc.to_csv(OUT / "rankweight_scores.csv", index=False, encoding="utf-8-sig")
    print("\n================ 排序集中度（按分数取前/后 N%）================")
    for scope, g in sc.groupby("口径", sort=False):
        print(f"\n---- {scope}（全样本 r_s {g['全样本r_s'].iloc[0]:+.2f}% / 胜率 {g['全样本胜率'].iloc[0]:.1f}%）----")
        cols = ["方案", "前10%_r_s", "前10%_胜率", "前20%_r_s", "前20%_胜率",
                "前30%_r_s", "后10%_r_s", "后10%_胜率"]
        print(g[cols].to_string(index=False))
    print(f"\n完成，用时 {time.time() - t0:.1f}s → {OUT}/rankweight_*.csv")


if __name__ == "__main__":
    main()
