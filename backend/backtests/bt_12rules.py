"""12 句交易忠告逐条验证（2026-12-16）。

三层口径：
- Part A 涨停池 previous_em：昨日封板时间 × 次日表现 → 规则 6/7（连板概率/弱势低开代理）。
- Part B sina 5 分钟分时（10-19~12-15，约 40 个交易日，采样 ~220 只）：
  规则 2/3/4/8/9/10/11 的分钟级真实验证。
- Part C 5 年日线缓存（5,207 只）：规则 5（一字板量大/量小）、规则 12（快跌慢涨/快涨慢跌）、
  以及规则 2/3/4 的日线大样本代理。

产出：backtests/bt5y/rules12_stats.json + 终端摘要。
"""
from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
KDIR = ROOT / "data" / "kline_cache_5y"
OUT = ROOT / "backtests" / "bt5y" / "rules12_stats.json"
MINDIR = ROOT / "backtests" / "bt5y" / "min5_cache"

import akshare as ak


def stats(returns, base=None) -> dict | None:
    a = np.array([r for r in returns if r is not None and np.isfinite(r)], dtype=float)
    if len(a) == 0:
        return None
    d = {"n": int(len(a)), "avg": round(float(a.mean()), 2), "win": round(float((a > 0).mean() * 100), 1),
         "med": round(float(np.median(a)), 2)}
    if base is not None:
        b = np.array([r for r in base if r is not None and np.isfinite(r)], dtype=float)
        if len(b):
            d["base_avg"] = round(float(b.mean()), 2)
            d["base_win"] = round(float((b > 0).mean() * 100), 1)
            d["base_n"] = int(len(b))
    return d


def lim_ratio(code: str) -> float:
    return 0.2 if code.startswith(("300", "301", "688", "689")) else 0.1


# ============================================================ Part A：涨停池封板时间（规则 6/7）
def part_a_pool() -> dict:
    """previous_em(D) = 昨日(D-1)涨停股今日(D)表现，含昨日封板时间。"""
    events = []  # (date, code, seal, next_pct)
    dates_tried, dates_ok = [], []
    from datetime import date, timedelta
    d = date(2026, 12, 15)
    n_fetched = 0
    while d >= date(2026, 11, 23) and n_fetched < 20:
        ds_ = d.strftime("%Y%m%d")
        try:
            p = ak.stock_zt_pool_previous_em(date=ds_)
            n_fetched += 1
            if p is not None and not p.empty:
                dates_ok.append(ds_)
                for _, r in p.iterrows():
                    seal = str(r.get("昨日封板时间") or "")
                    code = str(r.get("代码") or "").zfill(6)
                    pct = r.get("涨跌幅")
                    if seal and code and pd.notna(pct):
                        events.append((d.strftime("%Y-%m-%d"), code, seal, float(pct)))
        except Exception:
            n_fetched += 1
        time.sleep(0.45)
        d -= timedelta(days=1)
    print(f"[A] previous_em 抓取 {len(dates_ok)} 个交易日, {len(events)} 个封板事件")

    def zt_th(code):
        return 19.5 if lim_ratio(code) > 0.15 else 9.7

    buckets = {"≤10:00": [], "10~11:30": [], "13~14点": [], "14~14:30": [], ">14:30": []}
    for _, code, seal, nxt in events:
        if len(seal) != 6:
            continue
        t = seal
        if t <= "100000":
            buckets["≤10:00"].append((code, nxt))
        elif t <= "113000":
            buckets["10~11:30"].append((code, nxt))
        elif t <= "140000":
            buckets["13~14点"].append((code, nxt))
        elif t <= "143000":
            buckets["14~14:30"].append((code, nxt))
        else:
            buckets[">14:30"].append((code, nxt))

    out = {}
    for k, rows in buckets.items():
        if not rows:
            continue
        rets = [r for _, r in rows]
        zt = sum(1 for c, r in rows if r >= zt_th(c))
        up = sum(1 for r in rets if r > 0)
        out[k] = {"n": len(rows), "next_avg": round(float(np.mean(rets)), 2),
                  "next_med": round(float(np.median(rets)), 2),
                  "next_win": round(up / len(rows) * 100, 1),
                  "next_zt_rate": round(zt / len(rows) * 100, 1)}
    return out


# ============================================================ Part B：sina 5 分钟（规则 2/3/4/8/9/10/11）
BAR_DAYS = None  # 交易日列表（从第一只票推断）


def fetch_min(sym: str) -> pd.DataFrame | None:
    f = MINDIR / f"{sym}.json"
    if f.exists():
        try:
            return pd.DataFrame(json.loads(f.read_text()))
        except Exception:
            pass
    for attempt in (1, 2):
        try:
            raw = ak.stock_zh_a_hist_min_sina(symbol=sym, period="5")
            if raw is None or raw.empty:
                return None
            raw = raw.rename(columns={raw.columns[0]: "time"})
            MINDIR.mkdir(parents=True, exist_ok=True)
            f.write_text(raw.to_json(orient="records"))
            time.sleep(0.35)
            return raw
        except Exception:
            time.sleep(1.2 * attempt)
    return None


def build_days(sym: str, df: pd.DataFrame) -> list[dict]:
    """每交易日一条记录，含关键时点价格与次日数据。"""
    df = df.copy()
    df["time"] = df["time"].astype(str)
    df["d"] = df["time"].str[:10]
    df["hm"] = df["time"].str[11:16]
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    days = []
    for d, g in df.groupby("d"):
        g = g.sort_values("hm").reset_index(drop=True)
        rec = {"date": d, "o": float(g.iloc[0]["open"]), "c": float(g.iloc[-1]["close"]),
               "h": float(g["high"].max()), "l": float(g["low"].min())}
        for tag, hm in (("p0940", "09:40"), ("p1000", "10:00"), ("p1020", "10:20"),
                        ("p1030", "10:30"), ("p1330", "13:30"), ("p1430", "14:30")):
            sub = g[g["hm"] <= hm]
            rec[tag] = float(sub.iloc[-1]["close"]) if len(sub) else None
            rec[f"h_{tag}"] = float(sub["high"].max()) if len(sub) else None
            if tag == "p1030":
                rec["low_1030"] = float(sub["low"].min()) if len(sub) else None
        # 13:30 之后
        pm = g[g["hm"] > "13:30"]
        rec["h_pm"] = float(pm["high"].max()) if len(pm) else None
        # 10:30~13:30 振幅
        w = g[(g["hm"] > "10:30") & (g["hm"] <= "13:30")]
        if len(w) and rec["p1030"]:
            rec["amp_1030_1330"] = float((w["high"].max() - w["low"].min()) / rec["p1030"])
        else:
            rec["amp_1030_1330"] = None
        days.append(rec)
    days.sort(key=lambda x: x["date"])
    # 前收 / 涨停价 / 次日
    for i, r in enumerate(days):
        r["pre_c"] = days[i - 1]["c"] if i else None
        pc = r["pre_c"]
        r["limit"] = round(pc * (1 + lim_ratio(sym[2:])), 2) if pc else None
        r["next_o"] = days[i + 1]["o"] if i + 1 < len(days) else None
        r["next_c"] = days[i + 1]["c"] if i + 1 < len(days) else None
    return days


def part_b_intraday(codes: list[str]) -> dict:
    all_days = []
    n_ok = 0
    for i, code in enumerate(codes):
        sym = ("sh" if code.startswith(("6", "9")) else "sz") + code
        raw = fetch_min(sym)
        if raw is None or len(raw) < 100:
            continue
        n_ok += 1
        all_days.extend(build_days(sym, raw))
        if i % 40 == 0:
            print(f"[B] 分时抓取 {i}/{len(codes)} ...")
    print(f"[B] 完成 {n_ok}/{len(codes)} 只, {len(all_days)} 个股票日")

    R = {}

    # ---- 规则2：低开10分钟不翻红坚决卖出 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["pre_c"] or not r["p0940"] or r["next_c"] is None:
            continue
        op_pct = r["o"] / r["pre_c"] - 1
        if op_pct > -0.005 or op_pct < -0.099:
            continue
        rest = (r["c"] / r["p0940"] - 1) if r["p0940"] else None
        t1 = (r["next_c"] / r["p0940"] - 1)
        if r["p0940"] < r["pre_c"]:
            trig.append((rest, t1))
        else:
            ctrl.append((rest, t1))
    R["R2低开10分钟不翻红"] = {
        "触发_日内10:00起": stats([x[0] for x in trig], [x[0] for x in ctrl]),
        "触发_T+1": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "n触发": len(trig), "n对照": len(ctrl),
    }

    # ---- 规则3：高开2% 30分钟不涨停减半 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["pre_c"] or not r["p1030"] or r["next_c"] is None or not r["limit"]:
            continue
        op_pct = r["o"] / r["pre_c"] - 1
        if op_pct < 0.02:
            continue
        touched = r["h_p1030"] is not None and r["h_p1030"] >= r["limit"] - 0.005
        rest = r["c"] / r["p1030"] - 1
        t1 = r["next_c"] / r["p1030"] - 1
        (ctrl if touched else trig).append((rest, t1))
    R["R3高开2%_30分钟不涨停"] = {
        "不涨停_10:30后半日": stats([x[0] for x in trig], [x[0] for x in ctrl]),
        "不涨停_T+1": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "n触发": len(trig), "n对照(已触板)": len(ctrl),
    }

    # ---- 规则4：高开5% 20分钟不涨停清仓 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["pre_c"] or not r["p1020"] or r["next_c"] is None or not r["limit"]:
            continue
        op_pct = r["o"] / r["pre_c"] - 1
        if op_pct < 0.05:
            continue
        touched = r["h_p1020"] is not None and r["h_p1020"] >= r["limit"] - 0.005
        rest = r["c"] / r["p1020"] - 1
        t1 = r["next_c"] / r["p1020"] - 1
        (ctrl if touched else trig).append((rest, t1))
    R["R4高开5%_20分钟不涨停"] = {
        "不涨停_10:20后半日": stats([x[0] for x in trig], [x[0] for x in ctrl]),
        "不涨停_T+1": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "n触发": len(trig), "n对照(已触板)": len(ctrl),
    }

    # ---- 规则8：尾盘10分钟(30分钟窗)下杀 → 次日高开 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["p1430"] or r["next_o"] is None:
            continue
        tail = r["c"] / r["p1430"] - 1
        overnight = r["next_o"] / r["c"] - 1
        t1 = (r["next_c"] / r["c"] - 1) if r["next_c"] else None
        if tail <= -0.015:
            trig.append((overnight, t1))
        elif abs(tail) <= 0.003:
            ctrl.append((overnight, t1))
    R["R8尾盘下杀"] = {
        "尾盘30分钟跌1.5%+_次日隔夜": stats([x[0] for x in trig], [x[0] for x in ctrl]),
        "_次日T+1": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "n触发": len(trig), "n对照(尾盘平稳)": len(ctrl),
    }

    # ---- 规则9：尾盘急拉 → 次日低开 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["p1430"] or r["next_o"] is None:
            continue
        tail = r["c"] / r["p1430"] - 1
        overnight = r["next_o"] / r["c"] - 1
        t1 = (r["next_c"] / r["c"] - 1) if r["next_c"] else None
        if tail >= 0.02:
            trig.append((overnight, t1))
        elif abs(tail) <= 0.003:
            ctrl.append((overnight, t1))
    if trig:
        lo = sum(1 for x in trig if x[0] < 0) / len(trig) * 100
        lo_c = sum(1 for x in ctrl if x[0] < 0) / max(len(ctrl), 1) * 100
    else:
        lo = lo_c = 0.0
    R["R9尾盘急拉"] = {
        "尾盘30分钟涨2%+_次日隔夜": stats([x[0] for x in trig], [x[0] for x in ctrl]),
        "_次日T+1": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "次日低开率%": round(lo, 1), "对照低开率%": round(lo_c, 1),
        "n触发": len(trig), "n对照": len(ctrl),
    }

    # ---- 规则10：早盘急拉不封板 → 下午回落 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["h_p1030"] or not r["o"] or not r["limit"]:
            continue
        spike = r["h_p1030"] / r["o"] - 1
        if spike < 0.04:
            continue
        sealed = r["h_p1030"] >= r["limit"] - 0.005
        fade = r["c"] < r["h_p1030"]
        rest = (r["c"] / r["h_p1030"] - 1)
        t1 = (r["next_c"] / r["h_p1030"] - 1) if r["next_c"] else None
        (ctrl if sealed else trig).append((fade, rest, t1))
    R["R10早盘急拉不封板"] = {
        "不封板_下午回落率%": round(sum(1 for x in trig if x[0]) / max(len(trig), 1) * 100, 1),
        "不封板_自上午高点后半日": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "不封板_自高点T+1": stats([x[2] for x in trig], [x[2] for x in ctrl]),
        "封板对照_回落率%": round(sum(1 for x in ctrl if x[0]) / max(len(ctrl), 1) * 100, 1),
        "n触发": len(trig), "n对照(封板)": len(ctrl),
    }

    # ---- 规则11：早盘拉升后横盘 → 下午向上突破 ----
    trig, ctrl = [], []
    for r in all_days:
        if not r["p1030"] or not r["pre_c"] or r["p1330"] is None or r["amp_1030_1330"] is None:
            continue
        gain = r["p1030"] / r["pre_c"] - 1
        if not (0.02 <= gain <= 0.05):
            continue
        sideways = r["amp_1030_1330"] < 0.01
        brk = (r["h_pm"] is not None and r["p1330"] and r["h_pm"] / r["p1330"] - 1 >= 0.015)
        rest = (r["c"] / r["p1330"] - 1)
        t1 = (r["next_c"] / r["p1330"] - 1) if r["next_c"] else None
        (trig if sideways else ctrl).append((brk, rest, t1))
    R["R11早盘拉升后横盘"] = {
        "横盘_下午突破率%": round(sum(1 for x in trig if x[0]) / max(len(trig), 1) * 100, 1),
        "横盘_13:30后半日": stats([x[1] for x in trig], [x[1] for x in ctrl]),
        "横盘_T+1": stats([x[2] for x in trig], [x[2] for x in ctrl]),
        "对照(振幅>2%)_突破率%": round(sum(1 for x in ctrl if x[0]) / max(len(ctrl), 1) * 100, 1),
        "n触发": len(trig), "n对照": len(ctrl),
    }
    return R


# ============================================================ Part C：5 年日线（规则 5 / 12 / 2 / 3 / 4 代理）
def part_c_daily() -> dict:
    R = {}

    # ---- 规则5：一字板 量大 vs 量小 → 次日 ----
    yizi = {"量小(<0.3)": [], "中(0.3~1)": [], "量大(>1)": []}
    for f in sorted(KDIR.glob("*.csv")):
        code = f.stem
        try:
            df = pd.read_csv(f)
        except Exception:
            continue
        if len(df) < 60:
            continue
        o = df["open"].astype(float).to_numpy(); h = df["high"].astype(float).to_numpy()
        l = df["low"].astype(float).to_numpy(); c = df["close"].astype(float).to_numpy()
        v = df["volume"].astype(float).to_numpy()
        v5 = pd.Series(v).rolling(5).mean().to_numpy()
        th = 1 + lim_ratio(code)
        for i in range(6, len(c) - 1):
            if not (np.isfinite(o[i]) and np.isfinite(c[i - 1]) and c[i - 1] > 0 and np.isfinite(v5[i - 1]) and v5[i - 1] > 0):
                continue
            lim = round(c[i - 1] * th, 2)
            if o[i] >= lim - 0.005 and l[i] >= lim - 0.005 and c[i] >= lim - 0.005:
                vr = v[i] / v5[i - 1]
                gap = (o[i + 1] / c[i] - 1) * 100
                t1 = (c[i + 1] / c[i] - 1) * 100
                key = "量小(<0.3)" if vr < 0.3 else ("中(0.3~1)" if vr <= 1.0 else "量大(>1)")
                yizi[key].append((gap, t1))
    R["R5一字板量能"] = {
        k: {"次日隔夜%": stats([x[0] for x in rows]), "次日T+1%": stats([x[1] for x in rows])}
        for k, rows in yizi.items() if rows
    }

    # ---- 规则12：快跌慢涨是洗盘 / 快涨慢跌是出货 ----
    wash, ship = [], []
    for f in sorted(KDIR.glob("*.csv")):
        try:
            df = pd.read_csv(f)
        except Exception:
            continue
        if len(df) < 80:
            continue
        c = df["close"].astype(float).to_numpy()
        p = df["pct_change"].astype(float).to_numpy()
        for i in range(6, len(c) - 8):
            if not (np.isfinite(p[i]) and np.isfinite(c[i + 3]) and c[i + 3] > 0):
                continue
            # 快跌慢涨：单日≤-5%，随后3日每天0~+3%累计≥+3.5%
            if p[i] <= -5.0:
                seg = p[i + 1:i + 4]
                if (np.isfinite(seg).all() and (seg > 0).all() and (seg < 3).all()
                        and seg.sum() >= 3.5 and np.isfinite(c[i + 6])):
                    wash.append((c[i + 6] / c[i + 3] - 1) * 100)
            # 快涨慢跌：单日≥+5%，随后3日每天-3~0累计≤-3.5%
            if p[i] >= 5.0:
                seg = p[i + 1:i + 4]
                if (np.isfinite(seg).all() and (seg < 0).all() and (seg > -3).all()
                        and seg.sum() <= -3.5 and np.isfinite(c[i + 6])):
                    ship.append((c[i + 6] / c[i + 3] - 1) * 100)
    R["R12快跌慢涨vs快涨慢跌"] = {
        "快跌慢涨(洗盘)_慢涨完成后T+3": stats(wash),
        "快涨慢跌(出货)_慢跌完成后T+3": stats(ship),
    }

    # ---- 规则2/3/4 日线大样本代理 ----
    r2t, r2c, r3t, r3c, r4t, r4c = [], [], [], [], [], []
    for f in sorted(KDIR.glob("*.csv")):
        code = f.stem
        try:
            df = pd.read_csv(f)
        except Exception:
            continue
        if len(df) < 80:
            continue
        o = df["open"].astype(float).to_numpy(); c = df["close"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        th = 1 + lim_ratio(code)
        for i in range(6, len(c) - 6):
            pc = c[i - 1]
            if not (np.isfinite(o[i]) and pc > 0 and np.isfinite(c[i + 1])):
                continue
            op = o[i] / pc - 1
            gap = (o[i + 1] / c[i] - 1) * 100
            t1 = (c[i + 1] / c[i] - 1) * 100
            sealed = c[i] >= round(pc * th, 2) - 0.005
            if -0.099 < op <= -0.01:  # 低开≥1%
                if c[i] < pc:
                    r2t.append((gap, t1))
                else:
                    r2c.append((gap, t1))
            elif 0.02 <= op < 0.05 and not sealed:
                r3t.append((gap, t1))
            elif 0.02 <= op and sealed:
                r3c.append((gap, t1))
            elif op >= 0.05 and not sealed:
                r4t.append((gap, t1))
            elif op >= 0.05 and sealed:
                r4c.append((gap, t1))
    R["R2日线代理_低开1%不翻红"] = {"次日隔夜": stats([x[0] for x in r2t], [x[0] for x in r2c]),
                                  "次日T+1": stats([x[1] for x in r2t], [x[1] for x in r2c])}
    R["R3日线代理_高开2~5%未封板"] = {"次日隔夜": stats([x[0] for x in r3t], [x[0] for x in r3c]),
                                    "次日T+1": stats([x[1] for x in r3t], [x[1] for x in r3c])}
    R["R4日线代理_高开5%未封板"] = {"次日隔夜": stats([x[0] for x in r4t], [x[0] for x in r4c]),
                                  "次日T+1": stats([x[1] for x in r4t], [x[1] for x in r4c])}
    return R


def main() -> None:
    print("=" * 70)
    print("Part A：涨停池封板时间（规则6/7）")
    A = part_a_pool()
    print(json.dumps(A, ensure_ascii=False, indent=1))

    # 采样代码：涨停池活跃票 + 随机普通票
    print("=" * 70)
    print("Part B：sina 5 分钟（规则2/3/4/8/9/10/11）")
    pool_codes = []
    for d in ("20261215", "20261214", "20261211", "20261210", "20261204", "20261201"):
        try:
            p = ak.stock_zt_pool_em(date=d)
            if p is not None and not p.empty:
                pool_codes += [str(x).zfill(6) for x in p["代码"]]
        except Exception:
            pass
        time.sleep(0.4)
    pool_codes = list(dict.fromkeys(pool_codes))
    cache_codes = [f.stem for f in KDIR.glob("*.csv")]
    random.seed(42)
    rand_codes = random.sample(cache_codes, min(110, len(cache_codes)))
    sample = pool_codes[:110] + [c for c in rand_codes if c not in pool_codes[:110]]
    print(f"采样: 池活跃 {min(110, len(pool_codes))} + 随机 {len(sample) - min(110, len(pool_codes))} = {len(sample)} 只")
    B = part_b_intraday(sample)
    print(json.dumps(B, ensure_ascii=False, indent=1))

    print("=" * 70)
    print("Part C：5年日线（规则5/12 + 2/3/4代理）")
    C = part_c_daily()
    print(json.dumps(C, ensure_ascii=False, indent=1))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"A_pool": A, "B_intraday": B, "C_daily": C},
                              ensure_ascii=False, indent=1))
    print(f"\n已写入 {OUT}")


if __name__ == "__main__":
    main()
