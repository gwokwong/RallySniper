"""断板反包战法回测（用户 2026-12-10 口述规则，5 年日线 2021-01~2026-11）。

规则还原（全部可用日线现算，无前视）：
- 辨识度票：昨日为 ≥2 连板（lianban[T-1] ≥ 2）；首板断板（==1）作对照组。
- 断板日 T：昨日封板、今日未封板。
- 硬条件：放量（volume[T] / 前5日均量，分桶 <0.8 缩量 / 0.8-1.2 平量 /
  1.2-2 温和放量 / ≥2 巨量）——缩量=买盘枯竭是用户核心否定项。
- 收盘位置分桶：[0,+2]（最优）/-2~0（放宽）/-5~-2/-9.5~-5/≤-9.5（跌停，
  用户"龙头先跌停打没预期再反包"）/ [2,5] / [5,9.5]。
- 入场：T 收盘（尾盘买入）。出场（用户口径）：T+1 触板按涨停价卖出
  （近似 +9.7%/+19.7%），未触板 T+1 收盘卖；另记 T+1 开盘、T+5 收盘。
- 进化版：断板两日——T 断板后 T+1 仍未封板且盘中最低砸到 T 收盘 -5% 以下
  （深水吸筹），T+1 收盘入场，T+2 触板卖 / T+2 收盘卖。另按年统计该形态
  频次，验证"以前断一天就反包、现在断两天再反包"的说法。

输出：backtests/bt5y/duanban_stats.json + 控制台分组表。
用法: backend/.venv/bin/python backtests/bt_duanban_fanbao.py
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[1]
KDIR = BASE / "data" / "kline_cache_5y"
OUT = BASE / "backtests" / "bt5y" / "duanban_stats.json"
OUT.parent.mkdir(exist_ok=True, parents=True)

MIN_AMOUNT = 2e8
CLOSE_BINS = [(-1e9, -9.5, "跌停"), (-9.5, -5, "-9.5~-5"), (-5, -2, "-5~-2"),
              (-2, 0, "-2~0"), (0, 2, "0~+2"), (2, 5, "+2~+5"), (5, 9.5, "+5~+9.5")]
VOL_BINS = [(0, 0.8, "缩量<0.8"), (0.8, 1.2, "平量0.8-1.2"),
            (1.2, 2.0, "温和放量1.2-2"), (2.0, 1e9, "巨量>=2")]


def is_20pct(code: str) -> bool:
    return code.startswith(("300", "301", "688", "689"))


def sealed_arr(c: np.ndarray, h: np.ndarray, pct: np.ndarray, code: str) -> np.ndarray:
    thr = 19.7 if is_20pct(code) else 9.7
    return (pct >= thr) & (c >= h - 1e-9)


def load_names() -> dict[str, str]:
    try:
        return json.loads((BASE / "data" / "code_names.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def close_bin(p: float) -> str:
    for lo, hi, lab in CLOSE_BINS:
        if lo <= p < hi:
            return lab
    return "+5~+9.5"


def vol_bin(v: float) -> str:
    for lo, hi, lab in VOL_BINS:
        if lo <= v < hi:
            return lab
    return "缩量<0.8"


def agg(rows: list[dict], keys: tuple[str, ...], metric: str = "r_user") -> dict:
    df = pd.DataFrame(rows)
    out = {}
    for k, g in df.groupby(list(keys)):
        g = g[g["hold1"]]
        if g.empty:
            continue
        touch = float(g["touch"].mean() * 100)
        ru = g[metric].dropna()
        r5 = g["r5"].dropna() if "r5" in g.columns else pd.Series(dtype=float)
        rec = {"n": len(g), "上板率": round(touch, 1),
               "r_user_mean": round(float(ru.mean()), 2) if len(ru) else None,
               "r_user_med": round(float(ru.median()), 2) if len(ru) else None,
               "r_user_win": round(float((ru > 0).mean() * 100), 1) if len(ru) else None,
               "r1_close_mean": round(float(g["r1_close"].mean()), 2)
                                if "r1_close" in g.columns else None,
               "r1_open_mean": round(float(g["r1_open"].mean()), 2)
                               if "r1_open" in g.columns else None}
        if len(r5) > 100:
            rec["r5_mean"] = round(float(r5.mean()), 2)
            rec["r5_win"] = round(float((r5 > 0).mean() * 100), 1)
            rec["r5_n"] = len(r5)
        out[k if isinstance(k, str) else "/".join(str(x) for x in k)] = rec
    return out


def main() -> None:
    t0 = time.time()
    names = load_names()
    files = sorted(KDIR.glob("*.csv"))
    print(f"股票数 {len(files)}", flush=True)

    rows: list[dict] = []
    deep_rows: list[dict] = []
    for fi, p in enumerate(files):
        code = p.stem
        name = names.get(code, "")
        if "ST" in name.upper() or "退" in name or code.startswith(("4", "8", "92")):
            continue
        try:
            df = pd.read_csv(p, usecols=["date", "open", "close", "high", "low",
                                         "volume", "amount", "pct_change"])
        except Exception:  # noqa: BLE001
            continue
        if len(df) < 60:
            continue
        df = df.dropna(subset=["close", "pct_change"]).reset_index(drop=True)
        c = df["close"].to_numpy(float)
        o = df["open"].to_numpy(float)
        h = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        v = df["volume"].to_numpy(float)
        amt = df["amount"].to_numpy(float)
        pct = df["pct_change"].to_numpy(float)
        dates = df["date"].astype(str).str[:10].tolist()
        n = len(df)
        thr = 19.7 if is_20pct(code) else 9.7
        touch_ret = thr / 100 * 0.997          # 触板即按涨停价成交（近似）
        sealed = sealed_arr(c, h, pct, code)

        lian = np.zeros(n, dtype=int)
        run = 0
        for t in range(n):
            run = run + 1 if sealed[t] else 0
            lian[t] = run

        # 前5日均量（不含当日）
        v5 = np.full(n, np.nan)
        cs = np.concatenate([[0.0], np.cumsum(v)])
        for t in range(5, n):
            v5[t] = (cs[t] - cs[t - 5]) / 5.0

        for T in range(5, n - 1):
            if not (lian[T - 1] >= 1) or sealed[T]:
                continue                      # 只要"昨日涨停今日断板"
            if not np.isfinite(v5[T]) or v5[T] <= 0 or c[T] <= 0:
                continue
            if amt[T] < MIN_AMOUNT:
                continue
            lian_prev = int(lian[T - 1])
            ident = "连板>=2" if lian_prev >= 2 else ("首板断板" if lian_prev == 1 else None)
            if ident is None:
                continue
            vr = float(v[T] / v5[T])
            cb = close_bin(float(pct[T]))
            vb = vol_bin(vr)
            E = float(c[T])
            nxt_h = float(h[T + 1])
            touch = bool(nxt_h >= E * (1 + touch_ret))
            r_user = touch_ret * 100 if touch else (float(c[T + 1]) / E - 1) * 100
            r5 = (float(c[T + 5]) / E - 1) * 100 if T + 5 < n else np.nan
            op = (float(o[T + 1]) / E - 1) * 100
            op_bin = ("低开<0" if op < 0 else "平开0~2" if op < 2
                      else "高开2~5" if op < 5 else "高开>=5")
            r_wt = (touch_ret * 100 if touch
                    else (float(c[T + 1]) / float(o[T + 1]) - 1) * 100)
            rows.append({
                "code": code, "date": dates[T], "year": dates[T][:4],
                "ident": ident, "cb": cb, "vb": vb, "lian": lian_prev,
                "lian_h": ("2板" if lian_prev == 2 else "3板" if lian_prev == 3 else "4板+"),
                "day_dir": "拉回/阳" if c[T] >= o[T] else "回落/阴",
                "op_bin": op_bin, "r_wt": r_wt,
                "touch": touch, "r_user": r_user,
                "r1_close": (float(c[T + 1]) / E - 1) * 100,
                "r1_open": (float(o[T + 1]) / E - 1) * 100,
                "r5": r5, "hold1": True,
            })
            # 进化版：断板两日深水（T+1 未封板且最低砸到 T 收盘 -5% 以下）
            if T + 2 < n and not sealed[T + 1] and float(lo[T + 1]) <= E * 0.95:
                E2 = float(c[T + 1])
                touch2 = bool(float(h[T + 2]) >= E2 * (1 + touch_ret))
                deep_rows.append({
                    "code": code, "date": dates[T + 1], "year": dates[T + 1][:4],
                    "ident": ident, "lian": lian_prev,
                    "dip": round((float(lo[T + 1]) / E - 1) * 100, 2),
                    "touch": touch2,
                    "r_user": (touch_ret * 100 if touch2
                               else (float(c[T + 2]) / E2 - 1) * 100),
                    "r2_close": (float(c[T + 2]) / E2 - 1) * 100,
                    "r1_open2": (float(o[T + 2]) / E2 - 1) * 100,
                    "hold1": True,
                })
        if (fi + 1) % 1000 == 0:
            print(f"  {fi + 1}/{len(files)} 只，{time.time() - t0:.0f}s，事件 {len(rows)}", flush=True)

    if not rows:
        print("无事件")
        return
    result = {
        "meta": {"files": len(files), "events": len(rows), "deep_events": len(deep_rows),
                 "range": [rows[0]["date"], rows[-1]["date"]],
                 "entry": "断板日收盘买入；触板=次日触及涨停按涨停价卖，否则次日收盘卖",
                 "touch_ret": "≈+9.7%/+19.7%（未计费用、未计封板排队失败）"},
        "by_close": agg(rows, ("cb",)),
        "by_vol": agg(rows, ("vb",)),
        "by_close_x_vol": agg(rows, ("cb", "vb")),
        "by_ident": agg(rows, ("ident",)),
        "by_lian": agg([r for r in rows if r["ident"] == "连板>=2"], ("lian_h",)),
        "core_by_day": agg([r for r in rows
                            if r["ident"] == "连板>=2" and r["cb"] in ("-2~0", "0~+2")
                            and r["vb"] in ("温和放量1.2-2", "巨量>=2")], ("day_dir",)),
        "wt_by_open": agg([r for r in rows if r["ident"] == "连板>=2"], ("op_bin",), "r_wt"),
        "wt_by_open_core": agg([r for r in rows
                                if r["ident"] == "连板>=2" and r["cb"] in ("-2~0", "0~+2")
                                and r["vb"] in ("温和放量1.2-2", "巨量>=2")], ("op_bin",), "r_wt"),
        "wt_by_year": agg([r for r in rows
                           if r["ident"] == "连板>=2"
                           and r["op_bin"] in ("平开0~2", "高开2~5", "高开>=5")],
                          ("year",), "r_wt"),
        "wt_main_by_year": agg([r for r in rows
                                if r["ident"] == "连板>=2" and r["op_bin"] == "高开2~5"],
                               ("year",), "r_wt"),
        "wt_by_cb": agg([r for r in rows if r["ident"] == "连板>=2"], ("cb",), "r_wt"),
        "wt_by_cb_main": agg([r for r in rows
                              if r["ident"] == "连板>=2" and r["op_bin"] == "高开2~5"],
                             ("cb",), "r_wt"),
        "core": agg([r for r in rows
                     if r["ident"] == "连板>=2" and r["cb"] in ("-2~0", "0~+2")
                     and r["vb"] in ("温和放量1.2-2", "巨量>=2")], ("cb",)),
        "core_relaxed": agg([r for r in rows
                             if r["ident"] == "连板>=2" and r["cb"] in ("-5~-2", "-2~0", "0~+2")
                             and r["vb"] in ("温和放量1.2-2", "巨量>=2")], ("cb",)),
        "by_year_core": agg([r for r in rows
                             if r["ident"] == "连板>=2" and r["cb"] in ("-2~0", "0~+2")
                             and r["vb"] in ("温和放量1.2-2", "巨量>=2")], ("year",)),
        "by_year_all": agg(rows, ("year",)),
        "deep": agg(deep_rows, ("ident",)) if deep_rows else {},
        "deep_by_year": agg(deep_rows, ("year",)) if deep_rows else {},
    }
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    def show(title, d):
        print(f"\n== {title} ==")
        print(f"{'分组':<22}{'N':>7}{'上板率':>8}{'出场均':>8}{'中位':>8}{'胜率':>8}{'T+1收':>8}{'T+5':>8}")
        for k, r in sorted(d.items(), key=lambda x: -x[1]["n"]):
            f = lambda val, spec="{:>8.2f}": (spec.format(val) if isinstance(val, (int, float))
                                              else "       -")
            print(f"{k:<22}{r['n']:>7}{r['上板率']:>7.1f}%{f(r['r_user_mean'])}"
                  f"{f(r['r_user_med'])}{r['r_user_win']:>7.1f}%"
                  f"{f(r['r1_close_mean'])}"
                  f"{f(r.get('r5_mean'))}")

    show("断板日收盘位置（全部辨识度+首板对照）", result["by_close"])
    show("断板日量能", result["by_vol"])
    show("辨识度分组", result["by_ident"])
    show("连板高度（连板>=2 内）", result["by_lian"])
    show("核心规则 × 日内拉回/回落", result["core_by_day"])
    show("次日竞价弱转强入场（连板>=2，按开盘分桶）", result["wt_by_open"])
    show("次日弱转强入场（核心规则内，按开盘分桶）", result["wt_by_open_core"])
    show("弱转强入场（平开~高开>=5，分年稳健性）", result["wt_by_year"])
    show("弱转强主档（高开2~5，分年）", result["wt_main_by_year"])
    show("弱转强入场（连板>=2，按断板日收盘位置）", result["wt_by_cb"])
    show("弱转强主档（高开2~5，按断板日收盘位置）", result["wt_by_cb_main"])
    show("核心规则：连板>=2 + 放量 + 收盘-2~+2", result["core"])
    show("核心放宽：连板>=2 + 放量 + 收盘-5~+2", result["core_relaxed"])
    show("核心规则分年", result["by_year_core"])
    show("全部断板分年", result["by_year_all"])
    if result["deep"]:
        show("进化版：断板两日深水吸筹（T+1收盘入，T+2出场）", result["deep"])
        show("进化版分年", result["deep_by_year"])
    print(f"\n完成 {time.time() - t0:.0f}s -> {OUT}")


if __name__ == "__main__":
    main()
