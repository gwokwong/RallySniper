"""龙空龙·高低切三大窗口回测（窗口一/窗口三可量化部分）。

口径（K线缓存，2025-08-01 起）：
- 总龙头代理：截至昨日的市场最高连板股（streak_prev 最大）。
- 龙头断板：该股今日盘中触板但收盘未封，且未跌停（pct > -阈值+0.5）。
- 首板 = 当日封板且 streak==1；一进二 = 次日再封板。
窗口一：H1 龙头断板日 ∧ 同行业首板批量(≥3) → 晋级率/T+1/T+5；
        H2 对照 龙头连板健康日同行业首板批量（虹吸效应：提前接低位易失败？）；
        H3 基准 全部首板。
窗口三：冰点日 = mom5≤-5 ∧ 市场最高板（截至昨日）≤2；
        H4 冰点日首板且次日晋级（二进三确认）→ 晋级日收盘买 T+1/T+5；
        H5 基准 全部晋级二板。
"""
import sys, json
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")
from collections import defaultdict
from typing import Any

import numpy as np
import pandas as pd

from app import replay as rp
from app import datasource as ds

ARCHIVE = "/Users/xxwei/myspace/gupiao/backend/backtests/gaodiqie_result.json"
START = "2025-08-01"

bars = rp._load_bars()
dates = rp.trading_dates()
run = [d for d in dates if d >= START]
try:
    imap = ds.industry_map_full()
except Exception:
    imap = {}
mom5 = rp.market_momentum(5)

# ===== 每股一次遍历：sealed/touched/streak/首板事件/龙头断板事件 =====
fb_events: dict[str, list[tuple[str, str]]] = defaultdict(list)     # date -> [(code, ind)]
promoted_next: dict[tuple[str, str], bool] = {}                     # (code, fb_date) -> 次日再封
fb_ctx: dict[tuple[str, str], dict[str, Any]] = {}                  # (code, fb_date) -> {close,t1,t5}
lead_breaks: dict[str, set[str]] = defaultdict(set)                 # date -> 断板龙头行业
lead_alive_inds: dict[str, set[str]] = defaultdict(set)             # date -> 连板≥5仍在的健康龙头行业
day_max_prev: dict[str, int] = defaultdict(int)                     # date -> 截至昨日的市场最高板

for code, df in bars.items():
    if code.startswith(("4", "8", "92")) or len(df) < 30:
        continue
    ind = imap.get(code, "")
    p = df["pct_change"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
    sealed = (p >= th) & (c >= h * 0.995)
    pc = np.empty(len(p)); pc[0] = np.nan; pc[1:] = c[:-1]
    touched = (~np.isnan(pc)) & ((h / pc - 1) * 100 >= (th - 0.3))
    dtl = [str(x)[:10] for x in df["date"]]
    run_s = 0
    n = len(p)
    for j in range(n):
        prev_run = run_s              # 截至昨日的连板（更新前快照）
        run_s = run_s + 1 if sealed[j] else 0
        if j == 0:
            continue
        d = dtl[j]
        if d < START:
            continue
        sp = prev_run  # 截至昨日的连板（断板日不重置——断板时 prev_run 恰是要看的高度）
        day_max_prev[d] = max(day_max_prev[d], sp)
        # 龙头断板（昨日板≥5 + 今日触板未封 + 未跌停）
        if touched[j] and not sealed[j] and sp >= 5 and p[j] > -(th - 0.5):
            lead_breaks[d].add(ind)
        # 龙头健康（昨日板≥5 且今日继续封板/未断）
        if sp >= 5 and sealed[j]:
            lead_alive_inds[d].add(ind)
        # 首板事件
        if sealed[j] and run_s == 1 and j + 1 < n:
            fb_events[d].append((code, ind))
            key = (code, d)
            fb_ctx[key] = {"code": code, "ind": ind, "fb_date": d, "close": float(c[j]),
                           "promoted": bool(sealed[j + 1]),
                           "t1": (c[j + 1] / c[j] - 1) * 100,
                           "t5": (c[j + 5] / c[j] - 1) * 100 if j + 5 < n else np.nan}
            if j + 1 < n:
                promoted_next[key] = bool(sealed[j + 1])

# ===== 分组 =====
def gstats(items, label):
    items = [x for x in items if x is not None and np.isfinite(x.get("t5", np.nan))]
    if len(items) < 10:
        print(f"  {label}: 样本不足({len(items)})")
        return
    promo = sum(1 for x in items if x.get("promoted"))
    t1 = [x["t1"] for x in items]
    t5 = [x["t5"] for x in items]
    print(f"  {label}: {len(items)}件 一进二率{promo/len(items)*100:.1f}%"
          f" | T+1 {sum(t1)/len(t1):+.2f}%/{sum(1 for x in t1 if x>0)/len(t1)*100:.0f}%"
          f" | T+5 {sum(t5)/len(t5):+.2f}%/{sum(1 for x in t5 if x>0)/len(t5)*100:.0f}%")

h1, h1b, h2, h3 = [], [], [], []
h4, h5 = [], []
for d in run:
    lst = fb_events.get(d, [])
    if not lst:
        continue
    cnt_ind = defaultdict(int)
    for _c, ind in lst:
        cnt_ind[ind] += 1
    broken = lead_breaks.get(d, set())
    alive = lead_alive_inds.get(d, set())
    cold = d in cold_days if (cold_days := [x for x in run
        if (mom5.get(x) is not None and mom5[x] <= -5) and day_max_prev.get(x, 0) <= 2]) else False
    for code, ind in lst:
        x = fb_ctx.get((code, d))
        if x is None:
            continue
        h3.append(x)
        if broken and ind in broken and cnt_ind[ind] >= 3:
            h1.append(x)
        elif broken:
            h1b.append(x)
        if (not broken) and ind in alive and cnt_ind[ind] >= 3:
            h2.append(x)
        # 窗口三：冰点日首板 + 次日晋级
        if x.get("promoted"):
            if cold:
                h4.append(x)
            else:
                h5.append(x)

# D+1/D+2 平移版本：断板日的次日/两日后出现同题材批量首板
h1d1, h1d2 = [], []
idx = {d: k for k, d in enumerate(run)}
for k, d in enumerate(run):
    for off, bucket in ((1, h1d1), (2, h1d2)):
        dd = run[k + off] if k + off < len(run) else None
        if dd is None:
            continue
        if d in lead_breaks and dd in fb_events:
            inds_broken = lead_breaks[d]
            cnt_ind = defaultdict(int)
            for _c, i2 in fb_events[dd]:
                cnt_ind[i2] += 1
            for code, i2 in fb_events[dd]:
                x = fb_ctx.get((code, dd))
                if x and i2 in inds_broken and cnt_ind[i2] >= 3:
                    bucket.append(x)

print(f"断板事件天数: {len(lead_breaks)}（昨板≥5股触板未封）")
print("===== 窗口一：龙头断板 → 同题材低位首板 =====")
gstats(h1d1, "H1a 断板次日(D+1)·同题材首板批量(≥3)")
gstats(h1d2, "H1b 断板两日后(D+2)·同题材批量(≥3)")
gstats(h1, "H1 断板当日·同题材首板批量(≥3)")
gstats(h1b, "   断板日·其他行业首板")
gstats(h2, "H2 对照·龙头健康连板·同题材批量(虹吸)")
gstats(h3, "H3 基准·全部首板")

cold_days = [x for x in run if (mom5.get(x) is not None and mom5[x] <= -5)
             and day_max_prev.get(x, 0) <= 2]
print()
h4b = []
for d in cold_days:
    for code2, ind2 in fb_events.get(d, []):
        x2 = fb_ctx.get((code2, d))
        if x2:
            h4b.append(x2)
print("===== 窗口三：冰点日首板（可交易口径：当日收盘买）=====")
gstats(h4b, "H4b 冰点日·全部首板（当日收盘买）")
print(f"===== 窗口三：冰点日（mom5≤-5 ∧ 高度断层≤2）{len(cold_days)} 天 =====")
gstats(h4, "H4 冰点背景·首板晋级二板（晋级日收盘买）")
gstats(h5, "H5 基准·全部晋级二板")

json.dump({"h1": len(h1), "h2": len(h2), "h4": len(h4), "cold_days": cold_days},
          open(ARCHIVE, "w", encoding="utf-8"), ensure_ascii=False)
print(f"\n归档: {ARCHIVE}")
