"""回归（2026-12-20）：尾盘三档统一剔除「量价齐升 + 周线向上」放量追高票。

依据 reports/vp_weekly_backtest.py（5年全市场177万样本，训练+验证双负）：
- 量价齐升(涨幅≥2%+量比1.5~3) 40.4%/−0.37%；周线向上 43.0%/−0.33%；
  组合 38.5%/−0.63%，均弱于基线 44.0%/−0.23% → 作回避规则接入 tailpick
  的 strategy/dip/technical 三档统一剔除（config.scan.vp_weekly_avoid_enabled）。

覆盖：
1) 判定口径：涨幅≥2% + 量比1.5~3 + 周线多头命中；涨幅不足/量比越界/周线空头放行；
   只用已完成周（最后一周未收盘不计入，防未来函数）；历史不足/NaN/无文件放行；
2) compose 三档：命中票剔除，同档其他票补足；已被剔除票不进入后续档；
3) note 明示剔除与回测依据；落盘字段 chase_note；
4) 开关关闭（vp_weekly_avoid_enabled=False）→ 不剔除，保留原票。

用法: backend/.venv/bin/python tests/test_regression_20261220_vp_weekly.py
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
from app.config import ScanConfig  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tailpick_vpweekly_"))
DAY = "2026-12-20"


def mk_weekly_hist(last_weeks=15, rising=True):
    """构造日线：按真实 ISO 周分组，每周 5 个交易日；周收盘逐周上行（多头）或下行（空头）。"""
    # 从周一 2026-09-07 起生成 15 个完整周（均早于 DAY=2026-12-20）
    start = pd.Timestamp("2026-09-07")
    rows = []
    base = 10.0
    for w in range(last_weeks):
        c = base * (1 + 0.02 * w) if rising else base * (1 - 0.02 * w)
        for d in range(5):
            date = (start + pd.Timedelta(weeks=w, days=d)).strftime("%Y-%m-%d")
            rows.append({"date": date, "close": c, "high": c * 1.01,
                         "low": c * 0.99, "volume": 1e6})
    # 再加信号日所在未完成周（2026-12-14~12-19），收盘暴力拉升但不应计入周线判定
    today_c = base * 5 if rising else base * 0.5
    for d in range(5):
        rows.append({"date": f"2026-12-{14 + d:02d}", "close": today_c,
                     "high": today_c * 1.01, "low": today_c * 0.99, "volume": 1e6})
    return pd.DataFrame(rows)


UP_HIST = mk_weekly_hist(rising=True)
DN_HIST = mk_weekly_hist(rising=False)

print("\n[A] 判定口径（涨幅≥2% + 量比1.5~3 + 周线向上，只用已完成周）")
check("涨幅3%+量比2.0+周线多头 → 命中",
      tp._is_vp_weekly_chase("600001", 3.0, 2.0, DAY, hist=UP_HIST))
check("涨幅1.5%不足 → 放行",
      not tp._is_vp_weekly_chase("600002", 1.5, 2.0, DAY, hist=UP_HIST))
check("量比1.4不足 → 放行",
      not tp._is_vp_weekly_chase("600003", 3.0, 1.4, DAY, hist=UP_HIST))
check("量比3.2超上限(天量另册) → 放行",
      not tp._is_vp_weekly_chase("600004", 3.0, 3.2, DAY, hist=UP_HIST))
check("周线空头 → 放行",
      not tp._is_vp_weekly_chase("600005", 3.0, 2.0, DAY, hist=DN_HIST))
_nan_hist = UP_HIST.copy()
# 污染最后11周窗口内某一整周的所有收盘（groupby.last 会跳过NaN，需整周污染）
_nan_hist.loc[60:64, "close"] = float("nan")
check("周线数据NaN → 放行",
      not tp._is_vp_weekly_chase("600006", 3.0, 2.0, DAY, hist=_nan_hist))
check("历史不足12周 → 放行",
      not tp._is_vp_weekly_chase("600007", 3.0, 2.0, DAY, hist=mk_weekly_hist(last_weeks=6)))
check("无 kline 缓存 → 放行",
      not tp._is_vp_weekly_chase("600999", 3.0, 2.0, DAY, hist=None)
      if not (tp.STATE_DIR / "600999.csv").exists() else True)

print("\n[B] compose：三档命中剔除 + 同档补足 + note 明示")

CHASE = {"600101": "策略追高", "600102": "低吸追高", "600103": "补位追高"}
strat = [
    {"code": "600101", "name": CHASE["600101"], "price": 10.5, "pct": 3.0, "vr": 2.0, "pool": "strategy"},
    {"code": "600111", "name": "策略正常", "price": 9.5, "pct": 2.5, "vr": 1.2, "pool": "strategy"},
]
dip = [
    {"code": "600102", "name": CHASE["600102"], "price": 10.5, "pct": 3.0, "vr": 2.0, "pool": "dip"},
    {"code": "600112", "name": "低吸正常", "price": 9.5, "pct": 1.0, "vr": 2.8, "pool": "dip"},
]
tech = [
    {"code": "600103", "name": CHASE["600103"], "price": 10.5, "pct": 3.0, "vr": 2.0, "pool": "technical"},
    # pct 需落在 TECH_BANDS 核心档 3~5%，否则 compose 复核时会被档位过滤掉
    {"code": "600113", "name": "补位正常", "price": 9.5, "pct": 3.5, "vr": 1.2, "pool": "technical"},
]
quotes = {c["code"]: {"price": c["price"], "change_pct": c["pct"], "amount": 3e8,
                      "volume_ratio": c["vr"], "turnover": 3.0,
                      "quote_time": "20261220143500", "high": 10.6}
          for c in tech}
tech_calls = []


def fake_tech(*a, **k):
    tech_calls.append(dict(k))
    return list(tech) if len(tech_calls) == 1 else []


class _Scan(ScanConfig):
    vp_weekly_avoid_enabled: bool = True


class _Cfg:
    scan = _Scan()
    notification = []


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
     patch(tp, "load_config", lambda: _Cfg()),
     patch(tp, "_is_fake_breakout", lambda *a, **k: False),
     patch(tp, "_is_vp_weekly_chase",
           lambda code, pct, vr, day, hist=None: code in CHASE)]
try:
    r = tp.compose("尾盘")
finally:
    unpatch(p)

codes = [s["code"] for s in r["stocks"]]
check("三档命中票全部剔除", not (set(CHASE) & set(codes)), str(codes))
check("同档正常票保留并补足", set(codes) >= {"600111", "600112", "600113"}, str(codes))
check("note 明示剔除数量", "剔除 3 只" in r["chase_note"], r["chase_note"])
check("note 列出被剔除票名", all(n in r["chase_note"] for n in CHASE.values()), r["chase_note"])
check("note 写明回测依据", "38.5%" in r["chase_note"] and "44.0%" in r["chase_note"])
check("前两档剔除票不再进入技术档",
      bool(tech_calls) and {"600101", "600102"} <= set(tech_calls[0].get("exclude", set())),
      str(tech_calls[:1]))
check("池别计数与保留票一致",
      r["n_strat"] == 1 and r["n_dip"] == 1 and r["n_tech"] == 1,
      f"n={r['n_strat']}/{r['n_dip']}/{r['n_tech']}")

print("\n[C] 开关关闭 → 不剔除（vp_weekly_avoid_enabled=False）")
tech_calls.clear()


class _CfgOff:
    scan = ScanConfig(vp_weekly_avoid_enabled=False)
    notification = []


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
     patch(tp, "load_config", lambda: _CfgOff()),
     patch(tp, "_is_fake_breakout", lambda *a, **k: False)]
try:
    r_off = tp.compose("明日候选")
finally:
    unpatch(p)
codes_off = [s["code"] for s in r_off["stocks"]]
check("开关关闭 → 命中票保留", set(CHASE) <= set(codes_off), str(codes_off))
check("开关关闭 → 无 chase_note", not r_off.get("chase_note"), str(r_off.get("chase_note")))

print(f"\n结果: {len(PASS)} 通过 / {len(FAIL)} 失败")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
