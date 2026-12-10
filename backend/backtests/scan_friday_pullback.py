"""周五（12-05）涨停回调形态·全市场扫描（两段式，避开东财限流）。

段1 低价筛：腾讯批量实时（5221 只 / 66 请求）拿周五 OHLC；
    结合本地缓存（至12-01）判「近15交易日有封板」→ 生命线守住 → 候选。
段2 精判：候选逐只拉腾讯 fqkline 前复权日线（至12-05），跑冠军引擎
    （涨停回调/洗盘反包/强势续攻）+ 生命线/MA 位置，输出 watch/trigger。
"""
import sys, json, time
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")
from pathlib import Path
from collections import defaultdict

import numpy as np
import pandas as pd
import urllib.request

from app import datasource as ds
from app import mainwave as mw
from app.config import load_config

FRIDAY = "2026-12-05"
CACHE = Path("/Users/xxwei/myspace/gupiao/backend/data/kline_cache")
cfg = load_config()
rules = cfg.strategy_rules.model_dump()

# ===== 段1：全市场周五快照（腾讯批量） =====
codes = sorted(p.stem for p in CACHE.glob("*.csv"))
codes = [c for c in codes if not c.startswith(("4", "8", "92"))]
print(f"全市场代码 {len(codes)} 只，批量拉周五快照…", flush=True)
live: dict[str, dict] = {}
B = 80
for k in range(0, len(codes), B):
    batch = codes[k:k + B]
    pre = ",".join(("sz" if c.startswith(("0", "3")) else "sh") + c for c in batch)
    try:
        raw = urllib.request.urlopen("http://qt.gtimg.cn/q=" + pre, timeout=10).read().decode("gbk", "ignore")
    except Exception as exc:  # noqa: BLE001
        print("batch fail:", str(exc)[:50]); continue
    for seg in raw.strip().split(";"):
        if "~" not in seg:
            continue
        f = seg.split("~")
        if len(f) < 38 or not f[3]:
            continue
        try:
            live[f[2]] = {"name": f[1], "px": float(f[3]), "pre": float(f[4]),
                          "open": float(f[5]), "high": float(f[33]), "low": float(f[34]),
                          "vol": float(f[36]), "vr": float(f[49]) if f[49] else None}
        except (ValueError, IndexError):
            continue
    time.sleep(0.15)
print(f"周五快照 {len(live)} 只", flush=True)

# ===== 段1.5：本地缓存判「近15交易日有封板」+ 生命线 =====
def friday_screen(code: str, df: pd.DataFrame, q: dict) -> dict | None:
    c = df["close"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    p = df["pct_change"].to_numpy(dtype=float)
    n = len(c)
    th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
    sealed_idx = [j for j in range(max(0, n - 15), n) if p[j] >= th and c[j] >= h[j] * 0.995]
    if not sealed_idx:
        return None
    life = min(l[j] for j in sealed_idx[-3:])   # 最近封板日的最低价
    px, pre = q["px"], q["pre"]
    fri_pct = (px / pre - 1) * 100
    if px < life:                                # 生命线失守 → 放弃
        return None
    if fri_pct < -2:                             # 周五大跌 → 放弃
        return None
    return {"life": life, "last_zt": dtl_of(df, sealed_idx[-1]), "fri_pct": round(fri_pct, 2),
            "px": px, "gap_up": bool(q["open"] > pre)}


def dtl_of(df, j):
    return str(df["date"].iloc[j])[:10]


names = {}
try:
    names = ds.stock_code_names()
except Exception:  # noqa: BLE001
    names = {}
cands = []
for code in codes:
    q = live.get(code)
    if not q:
        continue
    nm = str(names.get(code, ""))
    if "ST" in nm.upper() or "退" in nm:
        continue
    f = CACHE / f"{code}.csv"
    if not f.exists():
        continue
    try:
        df = pd.read_csv(f)
    except Exception:  # noqa: BLE001
        continue
    r = friday_screen(code, df, q)
    if r:
        r.update({"code": code, "name": nm or q["name"]})
        cands.append(r)
print(f"段1 候选（封板近14日∧守生命线∧周五未大跌）: {len(cands)} 只", flush=True)

# ===== 段2：候选逐只拉腾讯 fqkline 至周五，跑冠军引擎 =====
def fqkline(code: str) -> pd.DataFrame | None:
    sym = ("sz" if code.startswith(("0", "3")) else "sh") + code
    url = f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,320,qfq"
    try:
        raw = urllib.request.urlopen(url, timeout=10).read().decode("utf-8", "ignore")
        data = json.loads(raw).get("data", {}).get(sym, {})
        arr = data.get("qfqday") or data.get("day") or []
        if not arr:
            return None
        rows = [{"date": str(b[0]), "open": float(b[1]), "close": float(b[2]),
                 "high": float(b[3]), "low": float(b[4]), "volume": float(b[5])} for b in arr]
        df = pd.DataFrame(rows)
        df["pct_change"] = df["close"].pct_change() * 100
        return df
    except Exception as exc:  # noqa: BLE001
        print(f"  fqkline {code} fail: {str(exc)[:40]}")
        return None


hits = []
print("段2 冠军引擎精判…", flush=True)
for k, r in enumerate(cands):
    df = fqkline(r["code"])
    if df is None or len(df) < 30:
        continue
    d = mw._indicators(df, r["code"], r["name"])
    fired = []
    for sname, fn in (("涨停回调", mw._strategy_limitup_pullback),
                      ("洗盘反包", mw._strategy_wash_reversal),
                      ("强势续攻", mw._strategy_strong_continue)):
        try:
            res = fn(d, rules)
        except Exception:  # noqa: BLE001
            continue
        if res.get("hit"):
            fired.append((sname, res.get("stage", ""), "；".join(res.get("reasons", []))[:70]))
    c = df["close"].astype(float)
    ma5 = float(d["ma5"].iloc[-1]); ma10 = float(d["ma10"].iloc[-1])
    vcp = d["vcp_ratio"].iloc[-1]
    hits.append({**r, "fired": fired, "px": float(c.iloc[-1]),
                 "ma5": round(ma5, 2), "ma10": round(ma10, 2),
                 "vcp": None if pd.isna(vcp) else round(float(vcp), 2)})
    if (k + 1) % 20 == 0:
        print(f"  … {k + 1}/{len(cands)}", flush=True)

print()
print("===== 周五（12-05）冠军战法命中清单 =====")
trig = [x for x in hits if any(s[1] == "trigger" for _, s, _ in [(0, f[1], 0) for f in x["fired"]])]
for x in sorted(hits, key=lambda x: -len(x["fired"])):
    if not x["fired"]:
        continue
    stages = " / ".join(f"{s}·{st or 'watch'}" for s, st, _r in [(f[0], f[1], f[2]) for f in x["fired"]])
    print(f"  {x['name']}({x['code']}) 现{x['px']:.2f} 周五{x['fri_pct']:+.1f}%｜{stages}")
    for sname, st, why in x["fired"][:2]:
        print(f"      ↳ {sname}: {why}")
    print(f"      ↳ MA5 {x['ma5']} MA10 {x['ma10']} VCP {x['vcp']} 生命线 {x['life']}")
n_trig = sum(1 for x in hits if any(f[1] == "trigger" for f in x["fired"]))
print(f"\n命中 {len(hits)} 只（其中 trigger 级 {n_trig} 只 / watch 级 {len(hits) - n_trig} 只）")
json.dump(hits, open("/Users/xxwei/myspace/gupiao/backend/backtests/friday_pullback_hits.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("归档: backtests/friday_pullback_hits.json")
