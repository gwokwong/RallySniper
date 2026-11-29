"""5 年长周期回测引擎（2021-12-01 ~ 2026-11-27）。

口径与实盘一致：
- 候选池 = 目标日之前 20 个交易日内有「收盘封板」的全市场股票（含当日）
- 信号 = 截断到目标日的真实战法 trigger（涨停回调/强势续攻/洗盘反包）
- 卖出 = 复刻 sellwatch._evaluate(confirm) 首次确认（通道1~5，含冷却前的单次确认口径）
- 闸门 = 点火溢价 / 炸板率 / 动量死区 / 大盘 MA20（全部用上一交易日或当日收盘已知数据）
- 无未来函数：指标只回看，闸门只用 T-1 及更早的收盘统计

输出 backend/backtests/bt5y/signals.parquet（逐笔信号 + 特征 + 卖出配对）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import mainwave as mw  # noqa: E402
from app.config import effective_config  # noqa: E402

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
KDIR = BASE / "data" / "kline_cache_5y"
IDXDIR = BASE / "data" / "index_5y"
OUTDIR = BASE / "backtests" / "bt5y"
START = "2021-12-01"
END = "2026-11-27"
WARMUP_BARS = 80          # 战法切片长度（>最大回看65）
MAX_HOLD = 120            # 卖出模拟最长持有交易日，超时按收盘强平
TH_MAP = {"main": 9.8, "cyb": 19.5, "kcb": 19.5}


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def board_of(code: str) -> str:
    if code.startswith(("688", "689")):
        return "kcb"
    if code.startswith(("300", "301")):
        return "cyb"
    return "main"


def load_data():
    files = sorted(KDIR.glob("*.csv"))
    names = {}
    try:
        names = json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    idx = pd.read_csv(IDXDIR / "sh000001.csv")
    idx["date"] = idx["date"].astype(str).str[:10]
    idx = idx.sort_values("date").reset_index(drop=True)
    dates = [d for d in idx["date"].tolist() if d >= "2021-01-01"]
    didx = {d: i for i, d in enumerate(dates)}
    c = idx.set_index("date")["close"].astype(float)
    ma20 = c.rolling(20).mean()
    regime_bull = {}
    regime_slope = {}
    for d in dates:
        if d not in c.index:
            continue
        i = c.index.get_loc(d)
        if isinstance(i, slice) or i < 25:
            continue
        m = float(ma20.iloc[i])
        mprev = float(ma20.iloc[i - 5])
        if not np.isfinite(m) or not np.isfinite(mprev) or mprev <= 0:
            continue
        slope = (m - mprev) / mprev
        regime_slope[d] = round(slope * 100, 3)
        regime_bull[d] = bool(float(c.iloc[i]) >= m and slope >= 0)
    log(f"数据文件 {len(files)}，交易日 {len(dates)}（{dates[0]}~{dates[-1]}）")
    return files, names, dates, didx, regime_bull, regime_slope


def build_market(dates, didx, names):
    """逐日市场统计：涨停家数/炸板率/最高连板/昨日池今日溢价/5日动量。"""
    zt_codes: dict[str, list[str]] = {}
    touched_n = np.zeros(len(dates), dtype=np.int64)
    sealed_n = np.zeros(len(dates), dtype=np.int64)
    max_streak = np.zeros(len(dates), dtype=np.int64)
    pct_sum = np.zeros(len(dates))
    pct_cnt = np.zeros(len(dates))
    prem_idx: list[int] = []
    prem_val: list[float] = []

    for p in KDIR.glob("*.csv"):
        code = p.stem
        if code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "close", "high", "pct_change", "volume"],
                             dtype={"close": "float32", "high": "float32",
                                    "pct_change": "float32", "volume": "float32"})
            df["date"] = df["date"].astype(str).str[:10]
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 200:
            continue
        pos = np.array([didx.get(d, -1) for d in df["date"]], dtype=np.int64)
        ok = pos >= 0
        if not ok.any():
            continue
        pos = pos[ok]
        close = df["close"].to_numpy(np.float64)[ok]
        high = df["high"].to_numpy(np.float64)[ok]
        pct = df["pct_change"].to_numpy(np.float64)[ok]
        th = TH_MAP[board_of(code)]
        sealed = (pct >= th) & (close >= high * 0.995)
        prev_close = np.concatenate([[np.nan], close[:-1]])
        touched = np.isfinite(prev_close) & ((high / prev_close - 1) * 100 >= th - 0.3)
        np.add.at(touched_n, pos, touched.astype(np.int64))
        np.add.at(sealed_n, pos, sealed.astype(np.int64))
        np.add.at(pct_sum, pos, pct)
        np.add.at(pct_cnt, pos, 1.0)
        # 连板高度
        st = np.zeros(len(pos), dtype=np.int64)
        run = 0
        for j in range(len(pos)):
            run = run + 1 if sealed[j] else 0
            st[j] = run
        np.maximum.at(max_streak, pos[sealed], st[sealed])
        # 昨日封板池今日溢价
        if len(pos) > 1:
            m = sealed[:-1]
            if m.any():
                prem_idx.extend(pos[1:][m].tolist())
                prem_val.extend(pct[1:][m].tolist())
        for j in np.nonzero(sealed)[0]:
            zt_codes.setdefault(dates[pos[j]], []).append(code)

    prem = pd.DataFrame({"i": prem_idx, "v": prem_val})
    prem_median = prem.groupby("i")["v"].median() if len(prem) else pd.Series(dtype=float)
    daily_mean = np.divide(pct_sum, np.maximum(pct_cnt, 1))
    mom5 = np.array([daily_mean[max(0, i - 4):i + 1].sum() if i >= 4 else np.nan
                     for i in range(len(dates))])
    meta = {}
    for i, d in enumerate(dates):
        meta[d] = {
            "n_zt": int(sealed_n[i]),
            "bomb_rate": round(float((touched_n[i] - sealed_n[i]) / touched_n[i] * 100), 2)
            if touched_n[i] > 0 and touched_n[i] >= sealed_n[i] else None,
            "max_streak": int(max_streak[i]),
            "premium": round(float(prem_median.get(i, np.nan)), 2) if i in prem_median.index else None,
            "mom5": round(float(mom5[i]), 2) if np.isfinite(mom5[i]) else None,
        }
    log(f"市场统计完成：涨停日均 {sealed_n.mean():.0f} 家")
    return meta, zt_codes, meta


def fast_exit(close, open_, high, low, pct, vol, ma5, ma10, ma20, vr, sealed, dates_s,
              buy_i: int, rules: dict, cost: float, trail_ma10: bool) -> dict:
    """复刻 sellwatch._evaluate(confirm) 的首个确认日（通道1~5）。"""
    n = len(close)
    tier_on = bool(rules.get("tier_enabled", False))
    thick = bool(tier_on and cost > 0 and (close[buy_i] / cost - 1) * 100 >= float(rules.get("tier_profit_pct", 0.30)) * 100)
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
    trail = bool(trail_ma10 and thick and rules.get("tier_ma10_trail", True))

    end = min(n - 1, buy_i + MAX_HOLD)
    for j in range(buy_i + 1, end + 1):
        cur, op = close[j], open_[j]
        p = pct[j]
        yin = (cur < op) or (p < 0)
        drop = abs(p)
        v = vr[j]
        m5, m10, m20 = ma5[j], ma10[j], ma20[j]
        prev_low = low[j - 1]
        # 1 天量破位
        if v >= surge_limit and yin and (cur < prev_low or (m5 > 0 and cur < m5)):
            return {"i": j, "reason": "天量破位"}
        # 2 20日线（严格/快速）
        if m20 > 0:
            m20p = ma20[j - 1]
            slope = (m20 - ma20[j - 5]) / ma20[j - 5] if j >= 5 and ma20[j - 5] > 0 else 0.0
            strict = cur < m20 * (1 - buffer) and m20p > 0 and close[j - 1] < m20p * (1 - buffer) and slope <= slope_limit
            fast = bool(rules.get("fast_break_enabled", True)) and cur < m20 * (1 - fast_pct) and yin
            if strict or fast:
                return {"i": j, "reason": "20日线破位"}
        # 3 急跌破位（缩量跌停 / 破MA10 / 厚利移动止盈）
        if m10 > 0:
            shrink_hit = bool(rules.get("rapid_drop_enabled", True)) and v <= shrink_ratio and drop >= shrink_drop * 100 and yin
            ma10_hit = bool(rules.get("ma10_break_enabled", True)) and cur < m10 and drop >= ma10_drop * 100 and yin
            if shrink_hit or ma10_hit or (trail and cur < m10 and yin):
                return {"i": j, "reason": "急跌破位"}
        # 4 MA10 连续破位
        if bool(rules.get("ma10_consec_enabled", True)) and m10 > 0:
            cnt = 0
            for k in range(j, max(j - ma10_n - 1, 0), -1):
                if ma10[k] > 0 and close[k] < ma10[k]:
                    cnt += 1
                else:
                    break
            if cnt >= ma10_n:
                return {"i": j, "reason": "MA10连续破位"}
        # 5 首板后第 N 次回踩 MA10
        if bool(rules.get("touch_ma10_exit_enabled", True)) and m10 > 0:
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
    j = end
    return {"i": j, "reason": "超时强平"}


def main() -> None:
    t_all = time.time()
    files, names, dates, didx, regime_bull, regime_slope = load_data()
    meta, zt_codes, _ = build_market(dates, didx, names)
    cfg = effective_config()
    rules = cfg.strategy_rules.model_dump()
    sell_stable = cfg.sell.model_dump()
    sell_monster = dict(sell_stable)
    sell_monster["tier_enabled"] = True
    sell_monster["tier_ma10_trail"] = False
    run_dates = [d for d in dates if START <= d <= END]
    log(f"回测区间 {run_dates[0]} ~ {run_dates[-1]}（{len(run_dates)} 个交易日）")

    # 预计算指标
    pre: dict[str, dict] = {}
    for p in files:
        code = p.stem
        if code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(p)
            df["date"] = df["date"].astype(str).str[:10]
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 260:
            continue
        if "turnover" not in df.columns:
            df["turnover"] = 0.0
        nm = names.get(code, code)
        try:
            ind = mw._indicators(df, code, nm)
        except Exception:  # noqa: BLE001
            continue
        keep = ["date", "open", "close", "high", "low", "volume", "pct_change",
                "ma5", "ma10", "ma20", "limit_up"]
        slim = ind[[c for c in keep if c in ind.columns]].copy()
        for c in slim.columns:
            if c != "date":
                slim[c] = slim[c].astype("float32")
        close = slim["close"].to_numpy(np.float64)
        vol = slim["volume"].to_numpy(np.float64)
        vr = np.ones(len(close))
        if len(close) > 5:
            base = pd.Series(vol).rolling(5).mean().shift(1).to_numpy()
            ok = np.isfinite(base) & (base > 0)
            vr[ok] = vol[ok] / base[ok]
        th = TH_MAP[board_of(code)]
        sealed = (slim["pct_change"].to_numpy(np.float64) >= th) & (close >= slim["high"].to_numpy(np.float64) * 0.995)
        dl = slim["date"].tolist()
        pre[code] = {
            "df": slim,
            "dates": dl,
            "close": close,
            "open": slim["open"].to_numpy(np.float64),
            "high": slim["high"].to_numpy(np.float64),
            "low": slim["low"].to_numpy(np.float64),
            "pct": slim["pct_change"].to_numpy(np.float64),
            "vol": vol,
            "ma5": slim["ma5"].to_numpy(np.float64),
            "ma10": slim["ma10"].to_numpy(np.float64),
            "ma20": slim["ma20"].to_numpy(np.float64),
            "vr": vr,
            "sealed": sealed,
            "turnover": ind["turnover"].to_numpy(np.float64) if "turnover" in ind.columns else np.zeros(len(close)),
            "amount": ind["amount"].to_numpy(np.float64) if "amount" in ind.columns else np.zeros(len(close)),
            "row": {d: j for j, d in enumerate(dl)},
        }
    log(f"指标预计算 {len(pre)} 只，耗时 {time.time() - t_all:.0f}s")

    strats = [("涨停回调", mw._strategy_limitup_pullback),
              ("强势续攻", mw._strategy_strong_continue),
              ("洗盘反包", mw._strategy_wash_reversal)]
    rows: list[dict] = []
    win_codes: list[str] = []
    t0 = time.time()

    for di, d in enumerate(run_dates):
        win_codes.append(d)
        if len(win_codes) > 19:
            win_codes.pop(0)
        cands: set[str] = set()
        for x in win_codes:
            cands.update(zt_codes.get(x, []))
        if not cands:
            continue
        mm = meta.get(d, {})
        for code in cands:
            s = pre.get(code)
            if s is None:
                continue
            i = s["row"].get(d)
            if i is None or i < 65:
                continue
            lo = max(0, i - WARMUP_BARS + 1)
            dslice = s["df"].iloc[lo:i + 1]
            hits = []
            for sname, fn in strats:
                try:
                    res = fn(dslice, rules)
                except Exception:  # noqa: BLE001
                    continue
                if res.get("hit") and res.get("stage") == "trigger":
                    hits.append((sname, res))
            if not hits:
                continue
            vr_i = float(s["vr"][i])
            to_i = float(s["turnover"][i])
            cls = mw.vp_combo_class(to_i, vr_i)
            vp_skip = bool(cfg.market_filter.vp_combo_filter_enabled and cls == "C1")
            # 特征
            c = s["close"][i]
            hi20 = float(np.max(s["high"][max(0, i - 19):i + 1]))
            g5 = (c / s["close"][i - 5] - 1) * 100 if i >= 5 else 0.0
            g10 = (c / s["close"][i - 10] - 1) * 100 if i >= 10 else 0.0
            g20 = (c / s["close"][i - 20] - 1) * 100 if i >= 20 else 0.0
            rng = s["high"][i] - s["low"][i]
            ush = (s["high"][i] - max(s["open"][i], c)) / rng if rng > 0 else 0.0
            # 最近封板与连板
            dsb, streak = None, 0
            for k in range(i, max(i - 20, -1), -1):
                if s["sealed"][k]:
                    dsb = i - k
                    st = 1
                    while k - st >= 0 and s["sealed"][k - st]:
                        st += 1
                    streak = st
                    break
            # 卖出配对
            ex_s = fast_exit(s["close"], s["open"], s["high"], s["low"], s["pct"], s["vol"],
                             s["ma5"], s["ma10"], s["ma20"], s["vr"], s["sealed"], s["dates"],
                             i, sell_stable, c, trail_ma10=False)
            ex_m = fast_exit(s["close"], s["open"], s["high"], s["low"], s["pct"], s["vol"],
                             s["ma5"], s["ma10"], s["ma20"], s["vr"], s["sealed"], s["dates"],
                             i, sell_monster, c, trail_ma10=False)
            fwd = {}
            for n_ in (1, 3, 5, 10, 20):
                fwd[f"f{n_}"] = round((s["close"][i + n_] / c - 1) * 100, 2) if i + n_ < len(s["close"]) else None
            hold_end = ex_s["i"]
            mdd = float(np.min(s["low"][i + 1:hold_end + 1] / c - 1) * 100) if hold_end > i else 0.0
            mfe = float(np.max(s["high"][i + 1:hold_end + 1] / c - 1) * 100) if hold_end > i else 0.0
            for sname, res in hits:
                rows.append({
                    "date": d, "code": code, "name": names.get(code, code), "strategy": sname,
                    "board": board_of(code), "price": round(float(c), 2),
                    "pct": round(float(s["pct"][i]), 2), "strength": res.get("strength", 0),
                    "vr": round(vr_i, 2), "turnover": round(to_i, 2), "vp_class": cls, "vp_skip": vp_skip,
                    "days_since_board": dsb, "streak": streak,
                    "ma10_gap": round((c / s["ma10"][i] - 1) * 100, 2) if s["ma10"][i] > 0 else None,
                    "ma20_gap": round((c / s["ma20"][i] - 1) * 100, 2) if s["ma20"][i] > 0 else None,
                    "dist20h": round((c / hi20 - 1) * 100, 2) if hi20 > 0 else None,
                    "g5": round(g5, 2), "g10": round(g10, 2), "g20": round(g20, 2),
                    "upper_shadow": round(ush * 100, 1), "amount_yi": round(float(s["amount"][i]) / 1e8, 2),
                    "n_zt": mm.get("n_zt"), "premium": mm.get("premium"),
                    "bomb_rate_prev": meta.get(dates[didx[d] - 1], {}).get("bomb_rate") if didx.get(d, 0) >= 1 else None,
                    "mom5_prev": meta.get(dates[didx[d] - 1], {}).get("mom5") if didx.get(d, 0) >= 1 else None,
                    "max_streak_prev": meta.get(dates[didx[d] - 1], {}).get("max_streak") if didx.get(d, 0) >= 1 else None,
                    "regime_bull": regime_bull.get(d),
                    "regime_slope": regime_slope.get(d),
                    "reason": " / ".join(res.get("reasons", []))[:200],
                    "buy_i": i,
                    "exit_s_date": s["dates"][ex_s["i"]], "exit_s_reason": ex_s["reason"],
                    "r_s": round((s["close"][ex_s["i"]] / c - 1) * 100, 2),
                    "hold_s": ex_s["i"] - i,
                    "exit_m_date": s["dates"][ex_m["i"]], "exit_m_reason": ex_m["reason"],
                    "r_m": round((s["close"][ex_m["i"]] / c - 1) * 100, 2),
                    "hold_m": ex_m["i"] - i,
                    "mdd": round(mdd, 2), "mfe": round(mfe, 2),
                    **fwd,
                })
        if (di + 1) % 100 == 0:
            log(f"进度 {di + 1}/{len(run_dates)} 信号 {len(rows)} {time.time() - t0:.0f}s")

    df = pd.DataFrame(rows)
    OUTDIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUTDIR / "signals.csv", index=False, encoding="utf-8-sig")
    log(f"完成：{len(df)} 条信号，{time.time() - t_all:.0f}s -> {OUTDIR / 'signals.csv'}")


if __name__ == "__main__":
    main()
