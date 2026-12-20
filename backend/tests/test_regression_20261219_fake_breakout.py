"""回归（2026-12-19）：尾盘三档统一剔除「放量突破」假信号。

依据 reports/volume_price_maxims.py 全市场回测：「放量突破」（收盘破前20日高点
+量比≥2）T+1 39.7%/−0.46%、验证段 36.7%/−1.10%，显著弱于基线 45.5%/−0.149%，
作为回避规则接入 tailpick 的 strategy/dip/technical 三档统一剔除。

覆盖：
1) 判定口径：破前20日高+量比≥2 命中；未破/量比不足/历史不足/NaN 放行；
   当日高点不计入 hi20（防未来函数）；仅取最近20根；
2) compose 三档：命中票全部剔除，同档其他票补足名额；已被剔除的票不重复进入后续档；
3) note：命中票写明在邮件 note，不做静默过滤；
4) 数据缺失（无历史文件）放行。

用法: backend/.venv/bin/python tests/test_regression_20261219_fake_breakout.py
"""
import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


def patch(obj, attr, value):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    return (obj, attr, old)


def unpatch(items):
    for obj, attr, old in items:
        setattr(obj, attr, old)


import app.datasource as ds  # noqa: E402
import app.market_scan as market_scan  # noqa: E402
import app.tailpick as tp  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tailpick_fakebreak_"))
DAY = "2026-12-19"


def mk_hist(highs, dates=None):
    dates = dates or [f"2026-11-{i + 1:02d}" for i in range(len(highs))]
    return pd.DataFrame({"date": dates, "high": highs,
                         "low": [h * 0.9 for h in highs], "close": highs})


H20 = mk_hist([10.0] * 20)

print("\n[A] 判定口径（与回测一致：收盘破前20日高 + 量比≥2）")
check("破前20日高+量比2.5 → 命中",
      tp._is_fake_breakout("600001", 10.5, 2.5, DAY, hist=H20))
check("未破前20日高 → 放行",
      not tp._is_fake_breakout("600002", 9.9, 2.5, DAY, hist=H20))
check("量比1.9不足 → 放行",
      not tp._is_fake_breakout("600003", 10.5, 1.9, DAY, hist=H20))
check("量比缺失 → 放行",
      not tp._is_fake_breakout("600003", 10.5, None, DAY, hist=H20))
check("历史不足20根 → 放行",
      not tp._is_fake_breakout("600004", 10.5, 3.0, DAY, hist=mk_hist([10.0] * 19)))
check("high含NaN → 放行",
      not tp._is_fake_breakout("600005", 10.5, 3.0, DAY,
                               hist=mk_hist([10.0] * 19 + [float("nan")])))
# 防未来函数：当日 high=100 不得进入 hi20，否则 price=10.5 不会命中
h_with_today = mk_hist([10.0] * 20 + [100.0],
                       dates=[f"2026-11-{i + 1:02d}" for i in range(20)] + [DAY])
check("当日高点不计入 hi20（无未来函数）",
      tp._is_fake_breakout("600006", 10.5, 3.0, DAY, hist=h_with_today))
# 仅取最近20根：更早的高点 50 不应影响
h_tail = mk_hist([50.0] * 5 + [10.0] * 20)
check("仅取最近20根高点",
      tp._is_fake_breakout("600007", 10.5, 3.0, DAY, hist=h_tail))

print("\n[B] compose：三档命中剔除 + 同档补足 + note 明示")

FAKE = {"600101": "策略假突破", "600102": "低放假突破", "600103": "补位假突破"}
strat = [
    {"code": "600101", "name": FAKE["600101"], "price": 10.5, "vr": 3.0, "pool": "strategy"},
    {"code": "600111", "name": "策略正常", "price": 9.5, "vr": 1.5, "pool": "strategy"},
]
dip = [
    {"code": "600102", "name": FAKE["600102"], "price": 10.5, "vr": 3.0, "pool": "dip"},
    {"code": "600112", "name": "低吸正常", "price": 9.5, "vr": 2.8, "pool": "dip"},
]
tech = [
    {"code": "600103", "name": FAKE["600103"], "price": 10.5, "vr": 3.0, "pool": "technical"},
    {"code": "600113", "name": "补位正常", "price": 9.5, "vr": 2.0, "pool": "technical"},
]
quotes = {c["code"]: {"price": c["price"], "change_pct": 4.0, "amount": 3e8,
                      "volume_ratio": c["vr"], "turnover": 3.0,
                      "quote_time": "20261219143500", "high": 10.6}
          for c in tech}
tech_calls = []


def fake_tech(*a, **k):
    tech_calls.append(dict(k))
    return list(tech) if len(tech_calls) == 1 else []


p = [patch(ds, "effective_trading_date", lambda: {"date": DAY}),
     patch(ds, "fresh_quote_map", lambda codes, day: quotes),
     patch(tp, "_blocked_buy_codes", lambda day: set()),
     patch(tp, "hot_board_codes", lambda: set()),
     patch(tp, "yesterday_zt_streaks", lambda: {}),
     patch(tp, "strategy_candidates", lambda *a, **k: list(strat)),
     patch(tp, "underwater_candidates", lambda *a, **k: list(dip)),
     patch(tp, "technical_candidates", fake_tech),
     patch(market_scan, "afternoon_unaccepted_breakout", lambda *a, **k: False),
     patch(tp, "_mark_box_top", lambda *a, **k: None),
     patch(tp, "etf_advice", lambda: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_etf_pre", lambda: {"buy": [], "sell": [], "near": []}),
     patch(tp, "_trading", lambda: False),
     patch(tp, "_is_fake_breakout",
           lambda code, price, vr, day, hist=None: code in FAKE)]
try:
    r = tp.compose("尾盘")
finally:
    unpatch(p)

codes = [s["code"] for s in r["stocks"]]
check("三档命中票全部剔除", not (set(FAKE) & set(codes)), str(codes))
check("同档正常票保留并补足", set(codes) >= {"600111", "600112", "600113"}, str(codes))
check("note 明示剔除数量", "剔除 3 只" in r["fake_note"], r["fake_note"])
check("note 列出被剔除票名", all(n in r["fake_note"] for n in FAKE.values()), r["fake_note"])
check("note 写明回测依据", "39.7%" in r["fake_note"] and "45.5%" in r["fake_note"])
check("前两档剔除票不再进入技术档",
      bool(tech_calls) and {"600101", "600102"} <= set(tech_calls[0].get("exclude", set())),
      str(tech_calls[:1]))
check("池别计数与保留票一致",
      r["n_strat"] == 1 and r["n_dip"] == 1 and r["n_tech"] == 1,
      f"n={r['n_strat']}/{r['n_dip']}/{r['n_tech']}")

print("\n[C] 数据缺失放行（无历史文件不误杀）")
p = [patch(tp, "STATE_DIR", TMP)]
try:
    check("无 kline 缓存 → 放行",
          not tp._is_fake_breakout("600999", 10.5, 3.0, DAY))
finally:
    unpatch(p)

print(f"\n结果: {len(PASS)} 通过 / {len(FAIL)} 失败")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
