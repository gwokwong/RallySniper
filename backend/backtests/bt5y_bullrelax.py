"""强市放宽卖出的专项验证（建立在 signals.csv 已有的逐笔信号上）。

对同一批买入信号，只改「卖出确认规则」重跑卖出配对，比较各变体：
- base        现行 6 通道（与 bt5y_engine.fast_exit 同口径）
- relax3      强市（指数站上MA20且MA20向上）时关闭第3通道「急跌破位」(缩量跌停/破MA10)
- relax3f     额外关闭第2通道的「快速破位」分支（单日破MA20超2%收阴）
- relax34     关闭第3通道 + 第4通道（MA10连续破位）
- relax345    关闭第3/4/5通道（只留天量、MA20 与超时强平）

用法：.venv/bin/python -m backtests.bt5y_bullrelax
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import mainwave as mw  # noqa: E402
from app.config import effective_config  # noqa: E402
from backtests.bt5y_engine import (  # noqa: E402
    BASE, KDIR, MAX_HOLD, OUTDIR, TH_MAP, board_of, load_data, log,
)

VARIANTS = {
    "base": {"ch3": False, "fast": False, "ch4": False, "ch5": False},
    "relax3": {"ch3": True, "fast": False, "ch4": False, "ch5": False},
    "relax3f": {"ch3": True, "fast": True, "ch4": False, "ch5": False},
    "relax34": {"ch3": True, "fast": False, "ch4": True, "ch5": False},
    "relax345": {"ch3": True, "fast": False, "ch4": True, "ch5": True},
    "relax3p": {"ch3": True, "fast": False, "ch4": False, "ch5": False, "min_profit": 10.0},
    "relax34p": {"ch3": True, "fast": False, "ch4": True, "ch5": False, "min_profit": 10.0},
}


def exit_variant(px: dict, buy_i: int, rules: dict, cost: float,
                 bull: np.ndarray, flags: dict) -> dict:
    """按变体规则找首个确认日。flags 为真表示「强市内关闭该通道」。"""
    close, open_, low, pct = px["close"], px["open"], px["low"], px["pct"]
    ma5, ma10, ma20, vr, sealed = px["ma5"], px["ma10"], px["ma20"], px["vr"], px["sealed"]
    n = len(close)
    tier_on = bool(rules.get("tier_enabled", False))
    thick = bool(tier_on and cost > 0
                 and (close[buy_i] / cost - 1) * 100 >= float(rules.get("tier_profit_pct", 0.30)) * 100)
    rapid = float(rules.get("tier_rapid_pct", 0.12)) if thick else float(rules.get("rapid_drop_pct", 0.08))
    shrink_drop = float(rules.get("tier_shrink_drop", 0.115)) if thick else float(rules.get("shrink_limit_drop", 0.095))
    shrink_ratio = float(rules.get("shrink_limit_ratio", 0.5))
    ma10_drop = float(rules.get("ma10_break_drop_pct", 0.05))
    buffer = float(rules.get("ma20_buffer", 0.01))
    slope_limit = float(rules.get("ma20_slope", -0.005))
    fast_pct = float(rules.get("fast_break_pct", 0.02))
    surge_limit = float(rules.get("volume_surge_ratio", 4.5))
    ma10_n = max(2, int(rules.get("ma10_consec_days", 2)))
    touch_th = max(2, int(rules.get("touch_ma10_count", 4)))
    touch_win = max(10, int(rules.get("touch_ma10_window", 30)))

    end = min(n - 1, buy_i + MAX_HOLD)
    for j in range(buy_i + 1, end + 1):
        cur, op, p = close[j], open_[j], pct[j]
        yin = (cur < op) or (p < 0)
        drop = abs(p)
        v = vr[j]
        m5, m10, m20 = ma5[j], ma10[j], ma20[j]
        b = bool(bull[j])  # 当日指数环境（收盘已知，无未来函数）
        if flags.get("min_profit") and b and cost > 0:
            # 只有已浮盈达标的单子才放宽（让盈利单跑），亏损单照常砍
            b = bool((cur / cost - 1) * 100 >= float(flags["min_profit"]))
        # 1 天量破位
        if v >= surge_limit and yin and (cur < low[j - 1] or (m5 > 0 and cur < m5)):
            return {"i": j, "reason": "天量破位"}
        # 2 20日线
        if m20 > 0:
            m20p = ma20[j - 1]
            slope = (m20 - ma20[j - 5]) / ma20[j - 5] if j >= 5 and ma20[j - 5] > 0 else 0.0
            strict = cur < m20 * (1 - buffer) and m20p > 0 and close[j - 1] < m20p * (1 - buffer) and slope <= slope_limit
            fast = (bool(rules.get("fast_break_enabled", True)) and not (flags["fast"] and b)
                    and cur < m20 * (1 - fast_pct) and yin)
            if strict or fast:
                return {"i": j, "reason": "20日线破位"}
        # 3 急跌破位
        if m10 > 0 and not (flags["ch3"] and b):
            shrink_hit = bool(rules.get("rapid_drop_enabled", True)) and v <= shrink_ratio and drop >= shrink_drop * 100 and yin
            ma10_hit = bool(rules.get("ma10_break_enabled", True)) and cur < m10 and drop >= ma10_drop * 100 and yin
            if shrink_hit or ma10_hit:
                return {"i": j, "reason": "急跌破位"}
        # 4 MA10 连续破位
        if bool(rules.get("ma10_consec_enabled", True)) and m10 > 0 and not (flags["ch4"] and b):
            cnt = 0
            for k in range(j, max(j - ma10_n - 1, 0), -1):
                if ma10[k] > 0 and close[k] < ma10[k]:
                    cnt += 1
                else:
                    break
            if cnt >= ma10_n:
                return {"i": j, "reason": "MA10连续破位"}
        # 5 首板回踩 MA10
        if bool(rules.get("touch_ma10_exit_enabled", True)) and m10 > 0 and not (flags["ch5"] and b):
            L = None
            for k in range(j, max(j - touch_win, -1), -1):
                if sealed[k]:
                    L = k
                    break
            if L is not None and j - L >= 3:
                cnt = 0
                prev_touch = False
                for k in range(L + 1, j + 1):
                    is_touch = ma10[k] > 0 and close[k] <= ma10[k] * 1.02 and pct[k] < 3.0
                    if is_touch and not prev_touch:
                        cnt += 1
                    prev_touch = is_touch
                if cnt >= touch_th:
                    return {"i": j, "reason": "首板回踩MA10极限"}
    return {"i": end, "reason": "超时强平"}


def summarize(s: pd.Series, hold: pd.Series) -> dict:
    v = pd.to_numeric(s, errors="coerce").dropna()
    if v.empty:
        return {"n": 0}
    win = v[v > 0]
    loss = v[v <= 0]
    pf = (win.sum() / abs(loss.sum())) if len(loss) and loss.sum() != 0 else float("inf")
    return {"n": len(v), "win": (v > 0).mean() * 100, "avg": v.mean(), "med": v.median(),
            "pf": pf, "pnl": v.sum() * 100, "hold": pd.to_numeric(hold, errors="coerce").mean()}


def main() -> None:
    log("装载信号与行情…")
    files, names, dates, didx, regime_bull, _ = load_data()
    df = pd.read_csv(OUTDIR / "signals.csv", encoding="utf-8-sig",
                     dtype={"code": str, "name": str})
    df["date"] = pd.to_datetime(df["date"])
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = df[df["hold_s"] > 0].copy()
    base = df[(df["strategy"] == "洗盘反包") & (df["board"] == "main") & (df["price"] <= 100)
              & (~df["vp_skip"].astype(bool))].copy()
    p = pd.to_numeric(base["premium"], errors="coerce")
    bm = pd.to_numeric(base["bomb_rate_prev"], errors="coerce")
    mo = pd.to_numeric(base["mom5_prev"], errors="coerce")
    base["gate_all"] = (p >= 3) & (bm.fillna(0) <= 45) & ~((mo >= -5) & (mo < 0))
    base["gate_nobomb"] = (p >= 3) & ~((mo >= -5) & (mo < 0))
    log(f"样本 {len(base)} 笔（现行闸门 {int(base['gate_all'].sum())}，无炸板闸门 {int(base['gate_nobomb'].sum())}）")

    codes = set(base["code"].astype(str))
    rules = effective_config().sell.model_dump()
    px = {}
    for code in sorted(codes):
        pth = KDIR / f"{code}.csv"
        if not pth.exists():
            continue
        try:
            raw = pd.read_csv(pth)
            ind = mw._indicators(raw, code, names.get(code, code))
        except Exception:  # noqa: BLE001
            continue
        close = ind["close"].to_numpy(np.float64)
        vol = ind["volume"].to_numpy(np.float64) if "volume" in ind.columns else np.zeros(len(close))
        vr = np.ones(len(close))
        for j in range(len(close)):
            if j >= 5 and vol[j - 5:j].mean() > 0:
                vr[j] = vol[j] / vol[j - 5:j].mean()
        ds_ = [str(x)[:10] for x in ind["date"].tolist()]
        th = TH_MAP[board_of(code)]
        px[code] = {
            "date": ds_,
            "row": {d: i for i, d in enumerate(ds_)},
            "close": close,
            "open": ind["open"].to_numpy(np.float64),
            "low": ind["low"].to_numpy(np.float64),
            "pct": ind["pct_change"].to_numpy(np.float64),
            "ma5": ind["ma5"].to_numpy(np.float64),
            "ma10": ind["ma10"].to_numpy(np.float64),
            "ma20": ind["ma20"].to_numpy(np.float64),
            "vr": vr,
            "sealed": (ind["pct_change"].to_numpy(np.float64) >= th)
                       & (close >= ind["high"].to_numpy(np.float64) * 0.995),
        }
    log(f"指标就绪 {len(px)} 只")

    all_dates = sorted(regime_bull)
    bull_arr = {c: np.array([bool(regime_bull.get(d, False)) for d in v["date"]], dtype=bool)
                for c, v in px.items()}

    idx = list(base.index)
    for vname, flags in VARIANTS.items():
        rets = np.full(len(base), np.nan)
        holds = np.full(len(base), np.nan)
        miss = 0
        for pos, (ridx, r) in enumerate(zip(idx, base.itertuples())):
            code = str(r.code)
            pxd = px.get(code)
            i = pxd["row"].get(str(r.date)[:10]) if pxd else None
            if i is None:
                miss += 1
                continue
            ex = exit_variant(pxd, i, rules, float(r.price), bull_arr[code], flags)
            rets[pos] = round((pxd["close"][ex["i"]] / pxd["close"][i] - 1) * 100, 2)
            holds[pos] = ex["i"] - i
        base[f"r_{vname}"] = rets
        base[f"h_{vname}"] = holds
        log(f"{vname}: 完成 {len(base) - miss} 笔（缺行情 {miss}）")

    # 报告
    subs = {"全样本（反包/主板/≤100/剔C1）": base,
            "现行闸门（点火+炸板+动量）": base[base["gate_all"]],
            "无炸板闸门（点火+动量）": base[base["gate_nobomb"]]}
    print()
    print("=" * 96)
    print(f"{'口径':30s}{'变体':10s}{'笔数':>6s}{'胜率':>8s}{'平均':>9s}{'盈亏比':>8s}{'持天':>7s}{'累计':>11s}")
    print("=" * 96)
    for sname, sub in subs.items():
        for vname in VARIANTS:
            st = summarize(sub[f"r_{vname}"], sub[f"h_{vname}"])
            if not st.get("n"):
                continue
            print(f"{sname:30s}{vname:10s}{st['n']:6d}{st['win']:7.1f}%{st['avg']:+8.2f}%"
                  f"{st['pf']:8.2f}{st['hold']:7.1f}{st['pnl']:+11.0f}")
        print("-" * 96)

    # 逐年对比（现行闸门）
    cur = subs["现行闸门（点火+炸板+动量）"].copy()
    cur["year"] = pd.to_datetime(cur["date"]).dt.year.astype(str)
    print()
    print("逐年（现行闸门口径）：卖出规则均值")
    print(f"{'年份':6s}{'笔数':>5s}" + "".join(f"{v:>10s}" for v in VARIANTS))
    for y, g in cur.groupby("year"):
        line = f"{y:6s}{len(g):5d}"
        for vname in VARIANTS:
            line += f"{pd.to_numeric(g[f'r_{vname}'], errors='coerce').mean():+9.2f}%"
        print(line)

    # 强市/弱市买入日拆分
    print()
    print("按买入日环境拆分（全样本）：base vs relax3")
    for lab, mask in (("强市买入", cur["regime_bull"] == True), ("弱市买入", cur["regime_bull"] == False)):  # noqa: E712
        g = cur[mask]
        a = pd.to_numeric(g["r_base"], errors="coerce").mean()
        c = pd.to_numeric(g["r_relax3"], errors="coerce").mean()
        print(f"  {lab}: n={len(g):4d} base {a:+.2f}%  relax3 {c:+.2f}%")

    out = OUTDIR / "bullrelax.csv"
    base.to_csv(out, index=False, encoding="utf-8-sig")
    log(f"明细 -> {out}")


if __name__ == "__main__":
    main()
