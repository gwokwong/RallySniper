# -*- coding: utf-8 -*-
"""「涨停后缩量回踩：等便宜 vs 等确认」对照回测（2026-12-20）。

用户提出的短视频思维框架，逐条量化：
  论点1  提前潜伏（回踩途中买入"等更低"）是错的 → 对照组 A1
  论点2  正确买点 = 缩量回踩不破防守位后，放量反包阳线收盘站回涨停实体上沿附近
         → 策略组 B（确认式）
  论点3  反包确认后缩量回踩不破反包阳线底部 → 加仓组 C
  纪律1  高位翻倍后的缩量回踩不看 → 对 B 做带/不带该过滤的对比
  纪律2  跌破防守位（涨停阳线最低点）形态作废 → 定义内置
  纪律3  没看到反包不碰 → B 的事件覆盖率即"等不到确认"的比例

口径（与 zt_pullback 系列一致）：
  严格 T+1：信号日收盘确认 → 次日开盘买入；主口径 T+2 收盘卖出，附持 5 日；
  扣费 0.13%；训练 <2025-07 / 验证 ≥2025-07 双段；剔除北交所 / ST / 一字板 /
  次日一字开盘买不进；所有条件只使用 ≤ 决策日数据（无前视）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

CACHE5Y = Path("backend/data/kline_cache_5y")
CACHE = Path("backend/data/kline_cache")
FEE = 0.13          # %
SPLIT = "2025-07-01"

PULL_WINDOW = 10    # 涨停后回踩观察窗（个交易日）
CONF_WINDOW = 12    # 反包确认最迟出现在 z+12
RUNUP_LOOKBACK = 60  # 高位翻倍回看窗
RUNUP_CAP = float(os.environ.get("FB_RUNUP_CAP", "2.0"))  # 涨停日收盘/前60日最低，≥该值剔除
FB_OUT = os.environ.get("FB_OUT", "reports/zt_fanbao_confirm.json")


def st(r) -> dict:
    r = np.asarray(r, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) == 0:
        return {"n": 0, "win": 0.0, "avg": 0.0, "med": 0.0}
    return {"n": int(len(r)), "win": round(float((r > 0).mean() * 100), 1),
            "avg": round(float(r.mean()), 2), "med": round(float(np.median(r)), 2)}


def load(code: str) -> pd.DataFrame | None:
    p5, p1 = CACHE5Y / f"{code}.csv", CACHE / f"{code}.csv"
    if not p5.exists():
        return None
    cols = ["date", "open", "close", "high", "low", "volume", "amount", "pct_change"]
    try:
        df = pd.read_csv(p5, usecols=cols)
        df["_src"] = 0
        if p1.exists():
            df1 = pd.read_csv(p1, usecols=cols)
            df1["_src"] = 1
            df = pd.concat([df, df1])
    except Exception:
        return None
    df["date"] = df["date"].astype(str).str[:10]
    df = df.drop_duplicates("date", keep="last").sort_values("date").reset_index(drop=True)
    # 量纲统一：各来源 volume 单位可能不同（股/手），用 amount/(close*volume)
    # 的中位数把 volume 归一到"股"口径，避免 5 年段与 12 月段拼接后量比失真。
    v_adj = df["volume"].astype(float).copy()
    for src in df["_src"].unique():
        m = (df["_src"] == src).to_numpy()
        g_v = df.loc[m, "volume"].to_numpy(float)
        g_amt = df.loc[m, "amount"].to_numpy(float)
        g_c = df.loc[m, "close"].to_numpy(float)
        ok = np.isfinite(g_v) & np.isfinite(g_amt) & np.isfinite(g_c) & (g_v > 0) & (g_c > 0) & (g_amt > 0)
        if ok.sum() >= 20:
            med = float(np.median(g_amt[ok] / (g_c[ok] * g_v[ok])))
            if 0.2 <= med <= 500:      # 合理量纲倍数
                v_adj[m] = df.loc[m, "volume"].to_numpy(float) * med
    df["v"] = v_adj
    return df


def scan_code(df: pd.DataFrame, code: str) -> dict[str, list[tuple]]:
    """返回 a1/b/c 三组事件：[(决策日, 收益T2, 收益C5, 日期字符串)]"""
    out = {"a1": [], "b": [], "c": [], "z_blind": [], "no_conf": 0, "pull_len": []}
    n = len(df)
    if n < 120:
        return out
    o = df["open"].to_numpy(float)
    c = df["close"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    v = df["v"].to_numpy(float)
    pct_raw = df["pct_change"].to_numpy(float)
    dates = df["date"].to_numpy()
    th = 19.5 if code[:3] in ("300", "301", "688", "689") else 9.8

    zt = np.where(np.isfinite(pct_raw), pct_raw >= th - 0.3, False)
    sealed = c >= h * 0.999
    not_yizi = (o < c * 0.999) & (l < c * 0.999)   # 一字板没有回踩语义，剔除

    zs = np.where(zt & sealed & not_yizi & (v > 0))[0]

    def buyable(j: int, ref_close: float) -> bool:
        """次日开盘可买：开盘未到涨停价。"""
        return j < n and np.isfinite(o[j]) and o[j] < ref_close * (1 + (th - 0.5) / 100)

    for z in zs:
        if z < RUNUP_LOOKBACK or z >= n - 3:
            continue
        defense = l[z]
        zc = c[z]
        # 纪律1：高位翻倍不看（只用 < z 的数据）
        runup_min = np.nanmin(l[max(0, z - RUNUP_LOOKBACK):z])
        if not np.isfinite(runup_min) or runup_min <= 0:
            continue
        if zc / runup_min >= RUNUP_CAP:
            continue
        # 盲目基准：涨停次日无条件买（等价格的反面参照：追涨停次日）
        if buyable(z + 1, c[z]) and z + 2 < n:
            out["z_blind"].append((z + 1, (c[z + 2] / o[z + 1] - 1) * 100 - FEE,
                                   np.nan, str(dates[z])))
        # 回踩日：z+1..z+PULL_WINDOW，收盘在涨停收盘下方、未破防守位、缩量
        pull = []
        for p in range(z + 1, min(z + 1 + PULL_WINDOW, n)):
            if l[p] <= defense:        # 纪律2：破防守位 → 形态作废，整段终止
                break
            if c[p] < zc and v[p] < v[z]:
                pull.append(p)
            if c[p] >= zc and p > z + 1:
                break                  # 未回踩直接走强，非本形态
        if not pull:
            continue
        p1 = pull[0]
        # ---- A1 提前潜伏：第一个回踩日次日开盘买入（"等更低"的实际执行）----
        if buyable(p1 + 1, c[p1]) and p1 + 2 < n:
            out["a1"].append((p1 + 1, (c[p1 + 2] / o[p1 + 1] - 1) * 100 - FEE,
                              (c[p1 + 6] / o[p1 + 1] - 1) * 100 - FEE if p1 + 6 < n else np.nan,
                              str(dates[p1])))
        # ---- B 等确认：缩量回踩后首个放量反包阳线 ----
        fired = False
        last_pull = pull[-1]
        mean_pull_v = float(np.mean([v[p] for p in pull]))
        for f in range(last_pull + 1, min(z + CONF_WINDOW + 1, n)):
            if l[f] <= defense:
                break                  # 确认前破防守位 → 作废
            if c[f] < zc:              # 还在回踩，继续等
                if v[f] < v[z]:
                    pull.append(f)
                    last_pull = f
                    mean_pull_v = float(np.mean([v[p] for p in pull]))
                continue
            # c[f] >= zc：反包尝试日
            yang = c[f] > o[f]
            vol_ok = v[f] >= 1.5 * mean_pull_v and v[f] > v[f - 1]
            near_top = zc * 0.995 <= c[f] <= zc * 1.06
            if yang and vol_ok and near_top and l[f] > defense:
                if buyable(f + 1, c[f]) and f + 2 < n:
                    hc = {hh: ((c[f + 1 + hh] / o[f + 1] - 1) * 100 - FEE
                               if f + 1 + hh < n else np.nan)
                          for hh in (1, 2, 3, 5, 8)}
                    out["b"].append((f + 1, (c[f + 2] / o[f + 1] - 1) * 100 - FEE,
                                     (c[f + 6] / o[f + 1] - 1) * 100 - FEE if f + 6 < n else np.nan,
                                     str(dates[f]), hc))
                    fired = True
                    out["pull_len"].append(len(pull))
                    # ---- C 反包后缩量回踩加仓 ----
                    for w in range(f + 1, min(f + 9, n - 2)):
                        if l[w] <= l[f]:       # 破反包阳线底部 → 放弃
                            break
                        if v[w] < 0.7 * v[f] and c[w] < c[f]:
                            if buyable(w + 1, c[w]) and w + 2 < n:
                                out["c"].append((w + 1, (c[w + 2] / o[w + 1] - 1) * 100 - FEE,
                                                 (c[w + 6] / o[w + 1] - 1) * 100 - FEE if w + 6 < n else np.nan,
                                                 str(dates[w])))
                            break
                break                      # 首次触及涨停收盘上方即结束等待（确认或失败）
        if not fired:
            out["no_conf"] += 1
    return out


def main() -> None:
    try:
        from app import datasource as ds  # noqa: E402
        names = ds.stock_code_names()
    except Exception:
        names = {}
    files = sorted(CACHE5Y.glob("*.csv"))
    rows = {"a1": [], "b": [], "c": [], "z_blind": []}
    pull_lens: list[int] = []
    n_stocks = 0
    no_conf = 0
    conf_total = 0
    pull_lens: list[int] = []
    for k, p in enumerate(files):
        code = p.stem
        if code.startswith(("4", "8", "92")):
            continue
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm:
            continue
        df = load(code)
        if df is None:
            continue
        n_stocks += 1
        res = scan_code(df, code)
        no_conf += res["no_conf"]
        pull_lens.extend(res["pull_len"])
        for key in rows:
            rows[key].extend((code, x[3], x[1], x[2],
                              x[4] if len(x) > 4 else None) for x in res[key])
        if k % 1000 == 0:
            print(f"  ... {k}/{len(files)} {code}", flush=True)

    # 同一代码同一决策日去重（不同涨停日窗口重叠）；跨代码同日保留
    def dedup_by_key(lst):
        seen, outl = set(), []
        for item in lst:
            key = (item[0], item[1])
            if key not in seen:
                seen.add(key)
                outl.append(item)
        return outl

    for key in rows:
        rows[key] = dedup_by_key(rows[key])
    conf_total = len(rows["b"])

    result: dict = {"meta": {"stocks": n_stocks, "fee_pct": FEE, "split": SPLIT,
                             "pull_window": PULL_WINDOW, "conf_window": CONF_WINDOW,
                             "runup_cap": RUNUP_CAP},
                    "coverage": {"no_conf": no_conf, "confirmed": conf_total,
                                 "pull_len_dist": {str(i): int((np.array(pull_lens) == i).sum())
                                                   for i in range(1, 6)} if pull_lens else {}},
                    "groups": {}}
    if pull_lens:
        pl = np.array(pull_lens)
        print(f"反包前回踩天数分布: " +
              ", ".join(f"{i}天={int((pl == i).sum())}({(pl == i).mean() * 100:.0f}%)"
                        for i in range(1, min(6, pl.max() + 1))))
    print(f"\n股票数 {n_stocks}；等不到反包确认的形态 {no_conf} 个，确认 {conf_total} 个"
          f"（确认率 {conf_total / max(1, no_conf + conf_total) * 100:.1f}%）")

    for key, lst in rows.items():
        if not lst:
            continue
        rb = np.array([x[2] for x in lst], float)
        rc = np.array([x[3] for x in lst], float)
        d = np.array([x[1] for x in lst])
        tm = d < SPLIT
        result["groups"][key] = {
            "t2_train": st(rb[tm]), "t2_valid": st(rb[~tm]),
            "c5_train": st(rc[tm]), "c5_valid": st(rc[~tm]),
        }
        # B 组持有期衰减曲线（验证段）
        if key == "b":
            for hh in (1, 2, 3, 5, 8):
                vals = np.array([x[4][hh] for x in lst
                                 if len(x) > 4 and x[4] and x[1] >= SPLIT
                                 and np.isfinite(x[4].get(hh, np.nan))], float)
                result["groups"][key][f"hold_{hh}_valid"] = st(vals)
        print(f"\n[{key}] 决策日 {len(lst)} 个")
        for tag in ("t2_train", "t2_valid", "c5_train", "c5_valid",
                    "hold_1_valid", "hold_2_valid", "hold_3_valid",
                    "hold_5_valid", "hold_8_valid"):
            if tag in result["groups"][key]:
                print(f"  {tag}: {result['groups'][key][tag]}")

    out_json = Path(FB_OUT)
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nJSON → {out_json}")


if __name__ == "__main__":
    main()
