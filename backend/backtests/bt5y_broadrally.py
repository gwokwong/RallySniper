"""普涨日（全面扩散）事件研究：历史同类日之后怎么走。

口径：
- 全市场宽度由 5 年前复权日线（含 pct_change）聚合而成，不含任何未来数据；
- 指数用上证 sh000001（本地 index_5y）；
- "普涨日"定义：当日上涨家数占比 >= 阈值 且 全市场中位涨幅 >= 阈值；
- 事件后收益按 T+1/T+2/T+3/T+5/T+10 收盘对收盘，T 日收盘为基准（可直接执行口径）；
- 同时看次日"高开兑现"：T+1 开盘涨幅 vs T+1 收盘涨幅（判断是否开盘就是高点）。

输出：
- backend/backtests/bt5y/market_daily.csv      每日宽度序列
- backend/backtests/bt5y/broadrally_events.csv 普涨日事件表
- backend/backtests/bt5y/broadrally_stats.json 分档统计
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
K5 = BASE / "data" / "kline_cache_5y"
IDX = BASE / "data" / "index_5y" / "sh000001.csv"
OUT = BASE / "backtests" / "bt5y"
START = "2021-12-01"


def board_th(code: str) -> float:
    if code.startswith(("688", "689")):
        return 19.4
    if code.startswith(("300", "301")):
        return 19.4
    return 9.7


def load_all() -> pd.DataFrame:
    frames = []
    for p in sorted(K5.glob("*.csv")):
        code = p.stem.zfill(6)
        try:
            df = pd.read_csv(p, usecols=["date", "close", "amount", "pct_change"])
        except Exception:  # noqa: BLE001
            continue
        if df.empty:
            continue
        df["code"] = code
        df["th"] = board_th(code)
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    out["pct_change"] = pd.to_numeric(out["pct_change"], errors="coerce")
    out["amount"] = pd.to_numeric(out["amount"], errors="coerce")
    return out


def build_daily(all_df: pd.DataFrame) -> pd.DataFrame:
    df = all_df.dropna(subset=["pct_change"]).copy()
    df["is_kcb"] = df["code"].str.startswith(("688", "689"))
    df["is_cyb"] = df["code"].str.startswith(("300", "301"))
    df["is_main"] = ~(df["is_kcb"] | df["is_cyb"])
    df["up"] = df["pct_change"] > 0
    df["lu"] = df["pct_change"] >= df["th"]
    df["ld"] = df["pct_change"] <= -df["th"]
    df["up5"] = df["pct_change"] >= 5

    g = df.groupby("date")
    daily = pd.DataFrame({
        "n": g.size(),
        "up_n": g["up"].sum(),
        "lu_n": g["lu"].sum(),
        "ld_n": g["ld"].sum(),
        "up5_n": g["up5"].sum(),
        "med_pct": g["pct_change"].median(),
        "mean_pct": g["pct_change"].mean(),
        "amount_yi": g["amount"].sum() / 1e8,
    })
    daily["up_ratio"] = daily["up_n"] / daily["n"]
    daily["kcb_med"] = df[df.is_kcb].groupby("date")["pct_change"].median()
    daily["cyb_med"] = df[df.is_cyb].groupby("date")["pct_change"].median()
    daily["main_med"] = df[df.is_main].groupby("date")["pct_change"].median()
    daily["tech_lead"] = daily["kcb_med"] - daily["main_med"]

    idx = pd.read_csv(IDX)
    idx["date"] = pd.to_datetime(idx["date"]).dt.strftime("%Y-%m-%d")
    idx = idx[["date", "open", "close"]].rename(columns={"open": "idx_open", "close": "idx_close"})
    idx["idx_pct"] = idx["idx_close"].pct_change() * 100
    idx["idx_ma20"] = idx["idx_close"].rolling(20).mean()
    idx["idx_pos60"] = idx["idx_close"] / idx["idx_close"].rolling(60).max() - 1
    idx["idx_r5"] = idx["idx_close"].pct_change(5) * 100
    idx["idx_r20"] = idx["idx_close"].pct_change(20) * 100
    idx["idx_above20"] = (idx["idx_close"] >= idx["idx_ma20"]).astype(int)

    m = daily.join(idx.set_index("date"), how="inner")
    return m.sort_index().reset_index().rename(columns={"index": "date"})


def fwd(m: pd.DataFrame) -> pd.DataFrame:
    out = m.copy()
    for k in (1, 2, 3, 5, 10):
        out[f"idx_f{k}"] = (out["idx_close"].shift(-k) / out["idx_close"] - 1) * 100
        out[f"med_f{k}"] = out["med_pct"].shift(-k)
        out[f"up_f{k}"] = out["up_ratio"].shift(-k)
        out[f"lu_f{k}"] = out["lu_n"].shift(-k)
    # 次日开盘缺口与日内路径（都以 T 日收盘为基准）
    out["idx_next_open_gap"] = (out["idx_open"].shift(-1) / out["idx_close"] - 1) * 100
    out["idx_next_close"] = (out["idx_close"].shift(-1) / out["idx_close"] - 1) * 100
    out["idx_next_intraday"] = ((out["idx_close"].shift(-1) / out["idx_open"].shift(-1)) - 1) * 100
    return out


def stat_block(d: pd.DataFrame) -> dict:
    n = len(d)
    if n == 0:
        return {}
    def s(col: str) -> dict:
        v = d[col].dropna()
        if v.empty:
            return {}
        return {"n": int(len(v)), "mean": round(float(v.mean()), 2),
                "median": round(float(v.median()), 2),
                "win": round(float((v > 0).mean() * 100), 1)}
    return {
        "n": n,
        "idx_f1": s("idx_f1"), "idx_f2": s("idx_f2"), "idx_f3": s("idx_f3"),
        "idx_f5": s("idx_f5"), "idx_f10": s("idx_f10"),
        "med_f1": s("med_f1"), "med_f3": s("med_f3"), "med_f5": s("med_f5"),
        "next_open_gap": s("idx_next_open_gap"),
        "next_intraday": s("idx_next_intraday"),
        "up_f1_mean": round(float(d["up_f1"].dropna().mean() * 100), 1) if d["up_f1"].notna().any() else None,
        "up_drop": round(float((d["up_f1"] - d["up_ratio"]).dropna().mean() * 100), 1) if d["up_f1"].notna().any() else None,
        "lu_f1_mean": round(float(d["lu_f1"].dropna().mean()), 0) if d["lu_f1"].notna().any() else None,
        "gap_up_then_fade": round(float(((d["idx_next_open_gap"] > 0.3) & (d["idx_next_intraday"] < 0)).mean() * 100), 1)
        if d["idx_next_open_gap"].notna().any() else None,
    }


def main() -> None:
    print("[1/4] 读取 5 年日线 ...", flush=True)
    all_df = load_all()
    print(f"      rows={len(all_df):,} codes={all_df['code'].nunique()}", flush=True)

    print("[2/4] 聚合每日宽度 ...", flush=True)
    m = build_daily(all_df)
    m = fwd(m)
    m.to_csv(OUT / "market_daily.csv", index=False, encoding="utf-8-sig")

    hist = m[(m["date"] >= START) & m["idx_f1"].notna()].copy()
    print(f"      交易日={len(hist)} {hist['date'].min()} ~ {hist['date'].max()}", flush=True)

    print("[3/4] 事件筛选 ...", flush=True)
    # 普涨日：上涨家数占比 >= 80% 且 中位涨幅 >= 2%
    hist["broad"] = (hist["up_ratio"] >= 0.80) & (hist["med_pct"] >= 2.0)
    # 科技领涨的普涨：科创中位 - 主板中位 >= 1.5pct
    hist["broad_tech"] = hist["broad"] & (hist["tech_lead"] >= 1.5)
    # 连续普涨：前一日也是普涨
    hist["broad_prev"] = hist["broad"].shift(1).fillna(False).astype(bool)
    hist["broad_2nd"] = hist["broad"] & hist["broad_prev"]
    # 指数当日也大涨
    hist["broad_strong"] = hist["broad"] & (hist["idx_pct"] >= 1.0)

    stats: dict = {}
    stats["all_days"] = stat_block(hist)
    stats["broad"] = stat_block(hist[hist["broad"]])
    stats["broad_tech"] = stat_block(hist[hist["broad_tech"]])
    stats["broad_2nd"] = stat_block(hist[hist["broad_2nd"]])
    stats["broad_2nd_tech"] = stat_block(hist[hist["broad_2nd"] & hist["broad_tech"]])

    # 科技领涨幅度分档
    tech_bins = []
    bt = hist[hist["broad"]].copy()
    if len(bt):
        for lo, hi, lab in [(-99, 0, "主板更强"), (0, 1.0, "科技略强 0~1"), (1.0, 2.0, "科技强 1~2"),
                            (2.0, 3.5, "科技强 2~3.5"), (3.5, 99, "科技极强 >3.5")]:
            sub = bt[(bt["tech_lead"] >= lo) & (bt["tech_lead"] < hi)]
            if len(sub):
                tech_bins.append({"label": lab, **stat_block(sub)})
    stats["tech_lead_bins"] = tech_bins

    # 位置分档：当日收盘距 60 日高点
    pos_bins = []
    for lo, hi, lab in [(-99, -10, "深跌后反弹(距60日高<-10%)"), (-10, -3, "中位(-10~-3%)"),
                        (-3, 0, "接近前高(-3~0%)"), (0, 99, "创新高")]:
        sub = bt[(bt["idx_pos60"] * 100 >= lo) & (bt["idx_pos60"] * 100 < hi)]
        if len(sub):
            pos_bins.append({"label": lab, **stat_block(sub)})
    stats["pos_bins"] = pos_bins

    # 量能分档：当日全市场成交额 / 过去20日均值
    bt["amt_ratio"] = bt["amount_yi"] / bt["amount_yi"].rolling(20).mean()
    vol_bins = []
    for lo, hi, lab in [(0, 1.0, "缩量<1.0"), (1.0, 1.15, "平量1.0~1.15"),
                        (1.15, 1.35, "温和放量1.15~1.35"), (1.35, 99, "剧烈放量>1.35")]:
        sub = bt[(bt["amt_ratio"] >= lo) & (bt["amt_ratio"] < hi)]
        if len(sub):
            vol_bins.append({"label": lab, **stat_block(sub)})
    stats["vol_bins"] = vol_bins

    cols = ["date", "n", "up_ratio", "med_pct", "mean_pct", "lu_n", "ld_n", "up5_n", "amount_yi",
            "kcb_med", "cyb_med", "main_med", "tech_lead", "idx_pct", "idx_close", "idx_pos60",
            "idx_r5", "idx_r20", "idx_above20", "broad", "broad_tech", "broad_2nd",
            "idx_next_open_gap", "idx_next_intraday", "idx_f1", "idx_f3", "idx_f5",
            "med_f1", "up_f1", "lu_f1"]
    ev = hist[hist["broad"]][cols].copy()
    ev["idx_pos60"] = (ev["idx_pos60"] * 100).round(1)
    ev = ev.round(3)
    ev.to_csv(OUT / "broadrally_events.csv", index=False, encoding="utf-8-sig")

    stats["meta"] = {"start": hist["date"].min(), "end": hist["date"].max(),
                     "days": int(len(hist)), "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")}
    (OUT / "broadrally_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

    print("[4/4] 完成", flush=True)
    for k in ("all_days", "broad", "broad_tech", "broad_2nd", "broad_2nd_tech"):
        b = stats.get(k) or {}
        if not b:
            print(f"  {k}: 无样本")
            continue
        f1 = b.get("idx_f1", {})
        print(f"  {k:14s} n={b['n']:3d} T+1均值={f1.get('mean')}% 胜率={f1.get('win')}% "
              f"T+3={b['idx_f3'].get('mean')}% T+5={b['idx_f5'].get('mean')}% "
              f"次日中位股={b['med_f1'].get('mean')}% 次日涨家占比={b['up_f1_mean']}%")


if __name__ == "__main__":
    main()
