"""箱体位置对尾盘/明日候选的增量研究；只读行情，不触发推荐或通知。

运行：backend/.venv/bin/python backend/backtests/bt_tailpick_box.py
箱体完全由信号日前的日线定义，收益扣除假设的往返成本0.20个百分点。
策略池为生产鬼手信号的5交易日窗口代理；不宣称复现完整实盘排序。
"""
from __future__ import annotations

import json
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.tdxwatch import _compute_signals

DATA = ROOT / "backend/data"
OUT = ROOT / "reports/box_candidates_20261216"
METRICS = ["tail_o1", "tail_c1", "tail_c5", "plan_o2", "plan_c2", "plan_c5"]
COST = 0.20
CONFIGS = [(10, .20), (20, .15), (20, .20), (20, .25), (40, .20)]


def box_features(df, window, width_limit):
    # 两个半窗口的均价接近，排除单边趋势被简单高低点误判成箱体。
    h = df.high.shift(1).rolling(window).max()
    l = df.low.shift(1).rolling(window).min()
    half = window // 2
    recent = df.close.shift(1).rolling(half).mean()
    earlier = df.close.shift(half + 1).rolling(window - half).mean()
    width = h / l - 1
    flat = (recent / earlier - 1).abs() <= .05
    box = (width <= width_limit) & flat
    return h, l, box


def classify(close, high, low, box):
    return np.select(
        [box & (close > high), box & (close <= high) & (close >= high * .97),
         box & (close < high * .97) & (close >= low), box & (close < low)],
        ["突破箱顶", "箱内近顶", "箱内中下部", "跌破箱底"], default="非箱体")


def summarize(df, metric):
    a = df[metric].dropna()
    if a.empty:
        return {"n": 0}
    net = a - COST
    daily = df.assign(net=df[metric] - COST).groupby("date").net.mean().dropna()
    return {"n": int(len(a)), "gross_mean": round(float(a.mean()), 4),
            "net_mean": round(float(net.mean()), 4),
            "net_median": round(float(net.median()), 4),
            "net_win": round(float((net > 0).mean() * 100), 2),
            "net_p10": round(float(net.quantile(.1)), 4),
            "days": int(len(daily)), "day_equal_net": round(float(daily.mean()), 4)}


def supplement(events):
    newhigh, years, stress = [], [], []
    for pool, col, metrics in [("技术补位", "technical", METRICS),
                                ("尾盘策略代理", "tail_strategy", METRICS[:3]),
                                ("明日策略代理", "plan_strategy", METRICS[3:])]:
        sub = events[events[col]]
        for label, mask in [("只留20日新高", sub.headroom.lt(0)), ("原池", sub.headroom.notna())]:
            for metric in metrics:
                newhigh.append({"pool": pool, "filter": label, "metric": metric,
                                **summarize(sub[mask], metric)})
        for year, part in sub.groupby(sub.date.str[:4]):
            for label, mask in [("原池", part.headroom.notna()),
                                ("剔除未突破箱体", ~part.w20_r20.isin(["箱内近顶", "箱内中下部"]))]:
                for metric in metrics:
                    years.append({"pool": pool, "year": year, "filter": label, "metric": metric,
                                  **summarize(part[mask], metric)})
        for metric in metrics:
            a = sub[metric]
            stress.append({"pool": pool, "metric": metric, "missing": int(a.isna().sum()),
                           "observed_net": float(a.mean() - COST),
                           "missing_assumed_minus30_net": float(a.fillna(-30).mean() - COST)})
    for name, rows in [("newhigh", newhigh), ("yearly_filters", years), ("execution_stress", stress)]:
        pd.DataFrame(rows).to_csv(OUT / f"{name}.csv", index=False)


def main():
    warnings.filterwarnings("ignore", category=FutureWarning)
    OUT.mkdir(parents=True, exist_ok=True)
    start = time.time()
    names = json.loads((DATA / "code_names.json").read_text())
    calendar = pd.read_csv(DATA / "kline_cache_5y/000001.csv").date.astype(str).to_numpy()
    cal_idx = {d: i for i, d in enumerate(calendar)}
    chunks = []
    audit = {"files": 0, "excluded_name_or_board": 0, "bad_order": 0,
             "pct_checked": 0, "pct_mismatch": 0, "prefix_checks": 0}
    for fi, path in enumerate(sorted((DATA / "kline_cache_5y").glob("*.csv"))):
        code = path.stem
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name or code.startswith(("4", "8", "92")):
            audit["excluded_name_or_board"] += 1
            continue
        df = pd.read_csv(path)
        if len(df) < 130:
            continue
        if not df.date.is_monotonic_increasing or df.date.duplicated().any():
            audit["bad_order"] += 1
            continue
        audit["files"] += 1
        c, o, h, l, v, amt, pct = (df[k].astype(float) for k in
                                      ["close", "open", "high", "low", "volume", "amount", "pct_change"])
        native = c.pct_change() * 100
        compare = native.notna() & pct.notna()
        audit["pct_checked"] += int(compare.sum())
        audit["pct_mismatch"] += int(((native - pct).abs()[compare] > .03).sum())
        scale = 2 if code.startswith(("300", "301", "688", "689")) else 1
        base = (amt >= 2e8) & (pct >= 0) & (pct < 9.5) & ~((pct / scale < 2) & (amt < 5e8))
        # 统一前向样本：必须有D+5，且个股与市场的下五个交易日逐日对应。
        idx = df.date.map(cal_idx)
        forward = idx.shift(-5).eq(idx + 5)
        base &= forward & (np.arange(len(df)) >= 130) & (c > 0) & (o.shift(-1) > 0)
        if not base.any():
            continue
        sigs = _compute_signals(df)
        hits = pd.Series(np.logical_or.reduce([sigs[k] for k in ["鬼手买进A", "鬼手买进B", "鬼手抄底"]]))
        plan_sig = hits.rolling(5, min_periods=1).max().astype(bool)
        # 按市场日历计算窗口，停牌不得让旧信号延长有效期。
        latest = idx.where(hits).ffill()
        plan_sig &= (idx - latest <= 4)
        tail_latest = latest.shift(1)
        tail_sig = (idx - tail_latest).between(1, 5)
        technical = pct.between(3, 5, inclusive="left")
        keep = base & (technical | plan_sig | tail_sig)
        if not keep.any():
            continue
        data = pd.DataFrame({"code": code, "date": df.date, "pct": pct,
                             "technical": technical, "plan_strategy": plan_sig,
                             "tail_strategy": tail_sig})
        for window, limit in CONFIGS:
            bh, bl, box = box_features(df, window, limit)
            key = f"w{window}_r{int(limit*100)}"
            data[key] = classify(c, bh, bl, box)
            if (window, limit) == (20, .20):
                data["headroom"] = (bh / c - 1) * 100
                data["vr5"] = v / v.shift(1).rolling(5).mean()
        data["tail_o1"] = (o.shift(-1) / c - 1) * 100
        data["tail_c1"] = (c.shift(-1) / c - 1) * 100
        data["tail_c5"] = (c.shift(-5) / c - 1) * 100
        data["plan_o2"] = (o.shift(-2) / o.shift(-1) - 1) * 100
        data["plan_c2"] = (c.shift(-2) / o.shift(-1) - 1) * 100
        data["plan_c5"] = (c.shift(-5) / o.shift(-1) - 1) * 100
        # 一字涨停开盘不假定能买入；一字跌停卖出记为缺失，披露无法退出的样本数。
        threshold = 19.7 if scale == 2 else 9.7
        oneprice = h.eq(l)
        blocked_entry = oneprice.shift(-1).fillna(False) & (pct.shift(-1) >= threshold)
        for metric, offset in [("tail_o1", 1), ("tail_c1", 1), ("tail_c5", 5),
                               ("plan_o2", 2), ("plan_c2", 2), ("plan_c5", 5)]:
            blocked_exit = oneprice.shift(-offset).fillna(False) & (pct.shift(-offset) <= -threshold)
            data[metric] = data[metric].mask(blocked_exit | (blocked_entry if metric.startswith("plan") else False))
        data["blocked_plan_entry"] = blocked_entry
        if audit["prefix_checks"] < 8:
            t = int(np.flatnonzero(keep)[len(np.flatnonzero(keep)) // 2])
            short = df.iloc[:t+1]
            for window, limit in CONFIGS:
                sh, sl, sb = box_features(short, window, limit)
                label = classify(short.close, sh, sl, sb)[-1]
                assert label == data[f"w{window}_r{int(limit*100)}"].iloc[t]
            prefix = _compute_signals(short)
            assert all(prefix[k][-1] == sigs[k][t] for k in sigs)
            audit["prefix_checks"] += 1
        chunks.append(data[keep])
        if fi % 800 == 0:
            print(f"{fi}/5207 files {time.time()-start:.1f}s", flush=True)
    events = pd.concat(chunks, ignore_index=True)
    events.to_csv(OUT / "events.csv.gz", index=False, compression="gzip")
    supplement(events)
    rows, yearly, filters, daily_compare = [], [], [], []
    for pool, col, metrics in [("技术补位", "technical", METRICS),
                                ("尾盘策略代理", "tail_strategy", METRICS[:3]),
                                ("明日策略代理", "plan_strategy", METRICS[3:])]:
        sub = events[events[col]]
        for window, limit in CONFIGS:
            key = f"w{window}_r{int(limit*100)}"
            for label, part in [("全部", sub), *list(sub.groupby(key))]:
                for metric in metrics:
                    rows.append({"pool": pool, "config": key, "group": label, "metric": metric, **summarize(part, metric)})
            if key != "w20_r20":
                continue
            is_inside = sub[key].isin(["箱内近顶", "箱内中下部"])
            conditions = [("原池", np.ones(len(sub), dtype=bool)),
                          ("剔除未突破箱体", ~is_inside),
                          ("只留箱体突破", sub[key].eq("突破箱顶")),
                          ("只留未突破箱体", is_inside),
                          ("箱内距顶至少3%", sub[key].eq("箱内中下部")),
                          ("箱内距顶至少5%", is_inside & sub.headroom.ge(5)),
                          ("箱顶突破且前5日量比>=1.5", sub[key].eq("突破箱顶") & sub.vr5.ge(1.5))]
            for label, mask in conditions:
                part = sub[mask]
                for metric in metrics:
                    filters.append({"pool": pool, "filter": label, "metric": metric, **summarize(part, metric)})
            for (year, label), part in sub.groupby([sub.date.str[:4], key]):
                for metric in metrics:
                    yearly.append({"pool": pool, "year": year, "group": label, "metric": metric, **summarize(part, metric)})
            for metric in metrics:
                before = sub.groupby("date")[metric].mean()
                after = sub[~is_inside].groupby("date")[metric].mean()
                paired = pd.concat([before.rename("before"), after.rename("after")], axis=1).dropna()
                diff = paired.after - paired.before
                rng = np.random.default_rng(20261216)
                # 按日期抽样，避免把同一天多只股票误当独立样本。
                boot = np.array([rng.choice(diff.to_numpy(), len(diff), replace=True).mean() for _ in range(1500)])
                daily_compare.append({"pool": pool, "metric": metric, "paired_days": len(diff),
                                      "delta_day_equal": round(float(diff.mean()), 4),
                                      "ci95_low": round(float(np.quantile(boot, .025)), 4),
                                      "ci95_high": round(float(np.quantile(boot, .975)), 4)})
    for name, content in [("groups", rows), ("yearly", yearly), ("filters", filters), ("daily_compare", daily_compare)]:
        pd.DataFrame(content).to_csv(OUT / f"{name}.csv", index=False)
    # 今天候选：箱体使用截至昨日的20日，现价使用保存的收盘候选快照。
    saved = json.loads((DATA / "tailpick_2026-12-16.json").read_text())
    current = []
    for item in saved["stocks"]:
        hist = pd.read_csv(DATA / f"kline_cache/{item['code']}.csv")
        hist = hist[hist.date < saved["date"]].tail(20)
        bh, bl = float(hist.high.max()), float(hist.low.min())
        drift = float(hist.close.iloc[10:].mean() / hist.close.iloc[:10].mean() - 1)
        width = bh / bl - 1
        box = len(hist) == 20 and width <= .20 and abs(drift) <= .05
        label = classify(np.array([item["price"]]), np.array([bh]), np.array([bl]), np.array([box]))[0]
        current.append({"code": item["code"], "name": item["name"], "pool": item["pool"],
                        "price": item["price"], "history_end": hist.date.iloc[-1], "top": round(bh, 3),
                        "bottom": round(bl, 3), "width_pct": round(width*100, 2),
                        "center_drift_pct": round(drift*100, 2), "headroom_pct": round((bh/item["price"]-1)*100, 2), "group": str(label)})
    pd.DataFrame(current).to_csv(OUT / "current_candidates.csv", index=False)
    metadata = {"signal_start": events.date.min(), "signal_end": events.date.max(),
                "events": len(events), "codes": int(events.code.nunique()), "audit": audit,
                "assumed_roundtrip_cost_pct": COST, "configurations": CONFIGS,
                "blocked_plan_entries": int(events.blocked_plan_entry.sum()),
                "missing_returns": {k: int(events[k].isna().sum()) for k in METRICS},
                "seconds": round(time.time()-start, 1),
                "limitations": ["历史当前存续股票池及当前ST名称过滤有幸存者偏差", "复权价50元阈值不适于历史原价，未用此软排序项", "日线收盘近似14:35，非分钟执行回放", "鬼手信号代理不含池内主升浪、实时承接、热门板块和六只排序", "明日按次日开盘成交，非昨收到+3%区间限价策略", "同股持有期重叠，非有资金约束的组合净值", "一字跌停无法退出收益置空，属于条件可成交统计"]}
    (OUT / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    print(pd.DataFrame(filters).to_string(index=False), flush=True)
    print(pd.DataFrame(current).to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
