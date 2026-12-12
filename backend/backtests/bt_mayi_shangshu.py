"""蚂蚁上树（连续小阳线沿 13 日线爬升）：口诀机械翻译 + 5 年全市场回测。

经典口诀（用户问「有用吗」）：低位区域连续 ≥5 根小阳线、股价沿 13 日均线
缓慢爬升、成交量温和放大，视为庄家吸筹，突破后看涨。

机械规则（避免前视偏差，全部用信号日及之前数据）：
- 小阳线：当日 pct_change ∈ (0, 3%]，未涨停（pct < 9.8/19.5 由 3% 上限自然排除）
- 连续 N 根（N=5 为主档，N=7 消融）：中间不允许破位（收盘不跌破 13 日线）
- 沿 13 日线：收盘 ∈ [MA13×0.98, MA13×1.06]，且 MA13 5 日斜率 ≥ 0
- 量能温和：每根小阳成交量 < 前 5 日均量 × 2（消融：不限量）
- 低位：收盘距近 60 日最高 ≤ -15%（消融：不限位置）
- 买入：第 N 根小阳收盘价；前向 T+1 开盘 / T+1 收盘 / T+5 / T+10 收盘

消融组合：full / 不限低位 / 不限量能 / 不贴线 / N=7 / 小阳上限 2%。
分年稳健性：主档按年份拆。

用法: backend/.venv/bin/python backtests/bt_mayi_shangshu.py
输出: backend/backtests/bt5y/mayi_stats.json + 控制台表格
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[1]
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y" / "mayi_stats.json"
OUT.parent.mkdir(exist_ok=True, parents=True)

YANG_HI = 3.0           # 小阳线上限（默认 3%，pct_change 为百分比单位）
MA_BAND_LO, MA_BAND_HI = 0.98, 1.06   # 贴 13 日线容忍带
VOL_MULT = 2.0          # 量能温和：单日量 < 前 5 日均量 × 2
LOW_DIST = -0.15        # 低位：距 60 日高 ≤ -15%
STREAK_N = 5


def detect(df: pd.DataFrame, yang_hi: float, need_low: bool,
           need_vol: bool, need_ma: bool, streak_n: int) -> list[dict]:
    c = df["close"].astype(float).to_numpy()
    o = df["open"].astype(float).to_numpy()
    p = df["pct_change"].astype(float).to_numpy()
    v = df["volume"].astype(float).to_numpy()
    dates = [str(x)[:10] for x in df["date"]]
    n = len(c)
    if n < 80:
        return []
    ma13 = pd.Series(c).rolling(13).mean().to_numpy()
    v5 = pd.Series(v).rolling(5).mean().to_numpy()
    hh60 = pd.Series(c).rolling(60).max().to_numpy()

    rows: list[dict] = []
    i = 1
    while i < n - 10:
        # 信号日候选：pct 合格、未破 13 日线（蚂蚁不破脚）
        if not (0 <= p[i] <= yang_hi and np.isfinite(ma13[i])
                and c[i] >= ma13[i] * MA_BAND_LO):
            i += 1
            continue
        # 向左数连续段（每根都需小阳+不破线）
        j = i
        while j - 1 >= 0 and 0 <= p[j - 1] <= yang_hi \
                and np.isfinite(ma13[j - 1]) and c[j - 1] >= ma13[j - 1] * MA_BAND_LO:
            j -= 1
        run = i - j + 1
        if run != streak_n:      # 只在首次凑满 N 根时触发一次，长段不重复计
            i += 1
            continue
        back = j
        conds = True
        if need_ma:              # 全程贴 13 日线 + 13 日线走平微升
            conds = all(c[k] <= ma13[k] * MA_BAND_HI
                        and ma13[k] >= (ma13[k - 5] if k >= 5 else ma13[0])
                        for k in range(back, i + 1))
        if conds and need_vol:   # 量能温和
            conds = all(v[k] < max(v5[k - 1], 1) * VOL_MULT for k in range(back, i + 1))
        if conds and need_low:   # 低位：距 60 日高回落 ≥15%
            conds = hh60[i] > 0 and c[i] <= hh60[i] * (1 + LOW_DIST)
        if conds:
            rows.append({
                "date": dates[i], "year": dates[i][:4],
                "r1_open": (o[i + 1] / c[i] - 1) * 100,
                "r1_close": (c[i + 1] / c[i] - 1) * 100,
                "r5": (c[i + 5] / c[i] - 1) * 100,
                "r10": (c[i + 10] / c[i] - 1) * 100,
            })
            i += streak_n        # 段内不重复触发
        else:
            i += 1
    return rows


def agg(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    df = pd.DataFrame(rows)
    out = {"n": len(df)}
    for k in ("r1_open", "r1_close", "r5", "r10"):
        s = df[k]
        out[k] = round(float(s.mean()), 2)
        out[k + "_med"] = round(float(s.median()), 2)
        out[k + "_win"] = round(float((s > 0).mean() * 100), 1)
    return out


def load_index() -> dict[str, float]:
    """上证指数日线 {date: close}，本地缓存，用于大盘中性化。"""
    cache = BASE / "backtests" / "bt5y" / "index_sh000001.json"
    if cache.exists():
        return json.loads(cache.read_text())
    import akshare as ak
    df = ak.index_zh_daily_sina(symbol="sh000001")
    out = {str(d)[:10]: float(c) for d, c in zip(df["date"], df["close"])}
    cache.write_text(json.dumps(out), encoding="utf-8")
    return out


def neutralize(rows: list[dict], idx: dict[str, float]) -> list[dict]:
    """减去同窗口指数收益（大盘同涨同跌剔除）。"""
    dts = sorted(idx)
    import bisect
    out = []
    for r in rows:
        i = bisect.bisect_left(dts, r["date"])
        if i + 10 >= len(dts):
            continue
        try:
            c0 = idx[dts[i]]
            m5 = (idx[dts[i + 5]] / c0 - 1) * 100
            m10 = (idx[dts[i + 10]] / c0 - 1) * 100
        except (KeyError, ZeroDivisionError):
            continue
        out.append({**r, "r5": r["r5"] - m5, "r10": r["r10"] - m10,
                    "r1_close": r["r1_close"] - (idx[dts[i + 1]] / c0 - 1) * 100})
    return out


def main() -> None:
    files = sorted(KDIR.glob("*.csv"))
    combos = {
        "full（低位+量能+贴线,N=5,阳≤3%）": dict(yang_hi=3.0, need_low=True, need_vol=True, need_ma=True, streak_n=5),
        "不限低位": dict(yang_hi=3.0, need_low=False, need_vol=True, need_ma=True, streak_n=5),
        "不限量能": dict(yang_hi=3.0, need_low=True, need_vol=False, need_ma=True, streak_n=5),
        "不贴13日线": dict(yang_hi=3.0, need_low=True, need_vol=True, need_ma=False, streak_n=5),
        "N=7（更长连续）": dict(yang_hi=3.0, need_low=True, need_vol=True, need_ma=True, streak_n=7),
        "小阳≤2%": dict(yang_hi=2.0, need_low=True, need_vol=True, need_ma=True, streak_n=5),
    }
    all_rows: dict[str, list] = {k: [] for k in combos}
    for f in files:
        try:
            df = pd.read_csv(f)
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 80 or "pct_change" not in df.columns:
            continue
        for name, kw in combos.items():
            all_rows[name].extend(detect(df, **kw))

    result = {name: {"overall": agg(rows)} for name, rows in all_rows.items()}
    # 大盘中性化（指数取数失败则跳过，如实标注）
    try:
        idx = load_index()
        result["neutral（大盘调整后）"] = {
            name: {"overall": agg(neutralize(all_rows[name], idx))}
            for name in ("full（低位+量能+贴线,N=5,阳≤3%）", "不限低位", "小阳≤2%")}
    except Exception as exc:  # noqa: BLE001
        result["neutral（大盘调整后）"] = {"error": str(exc)[:120]}
    # 分年：主档
    main_rows = all_rows["full（低位+量能+贴线,N=5,阳≤3%）"]
    by_year: dict[str, dict] = {}
    if main_rows:
        mdf = pd.DataFrame(main_rows)
        for y, g in mdf.groupby("year"):
            by_year[y] = {"n": len(g),
                          "r5": round(float(g["r5"].mean()), 2),
                          "r5_win": round(float((g["r5"] > 0).mean() * 100), 1),
                          "r10": round(float(g["r10"].mean()), 2)}
    result["_by_year_full"] = by_year
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"蚂蚁上树 5 年回测：{len(files)} 只 | 输出 {OUT}")
    print(f"{'组合':<28}{'N':>7}{'T+1开':>8}{'T+1收':>8}{'T+5':>8}{'T+5胜率':>8}{'T+10':>8}{'T+10胜率':>8}")
    for name, r in result.items():
        if name.startswith("_"):
            continue
        if name.startswith("neutral"):
            print("\n大盘调整后（减同窗口上证收益）：")
            if "error" in r:
                print(f"  指数取数失败，跳过: {r['error']}")
                continue
            for n2, r2 in r.items():
                o = r2.get("overall", {})
                if o.get("n", 0) == 0:
                    print(f"  {n2}: N=0 {r2}")
                    continue
                print(f"  {n2:<26}{o['n']:>7}{o['r5']:>8.2f}{o['r5_win']:>7.1f}%{o['r10']:>8.2f}{o['r10_win']:>7.1f}%")
            continue
        o = r["overall"]
        if o.get("n", 0) == 0:
            print(f"{name:<28}{'0':>7}")
            continue
        print(f"{name:<28}{o['n']:>7}{o['r1_open']:>8.2f}{o['r1_close']:>8.2f}"
              f"{o['r5']:>8.2f}{o['r5_win']:>7.1f}%{o['r10']:>8.2f}{o['r10_win']:>7.1f}%")
    print("\n主档分年：")
    for y, r in by_year.items():
        print(f"  {y}: n={r['n']} T+5 {r['r5']:+.2f}%/胜率{r['r5_win']}% T+10 {r['r10']:+.2f}%")


if __name__ == "__main__":
    main()
