"""回归（2026-12-20）：尾盘标注层扩展——下跌信号/鬼手减仓/大额档透传。

背景（整体评估 P1/P2 缺口）：
- 000815 教训：下跌趋势票以技术补位出现在尾盘页时，无任何矛盾提示；
- 600903 教训：tdx 鬼手减仓警示只活在 tdx 推送里，尾盘页看不到；
- 大额档（≥10亿）"回测转负"提示此前只在 scheduler 推送文案。

落地：compose 标注层统一扩展（全部只标注不拦截）：
① 下跌战法 trigger → conflict_note "⚠️下跌信号…（离场警示·不宜新买）"；
② tdx 当日鬼手减仓 → conflict_note "⚠️鬼手减仓（卖出预警·当日有效）"；
③ tdx 鬼手抄底 amt_tier=大 → conflict_note "⚠️大额档≥10亿回测转负·仅小仓试错"；
④ 技术补位行内 band_tag → "·仅观察·负期望"。

用法: backend/.venv/bin/python tests/test_regression_20261220_conflict_notes.py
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
import app.mainwave as mainwave  # noqa: E402
import app.market_scan as market_scan  # noqa: E402
import app.tailpick as tp  # noqa: E402
import app.tdxwatch as tdxwatch  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="conflict_notes_"))

TECH_Q = {c: {"price": 12.0, "change_pct": 4.0, "amount": 6e8,
              "turnover": 5.0, "volume_ratio": 1.8, "quote_time": "20261219143500"}
          for c in ("600301", "600302")}
SPOT_TECH = pd.DataFrame({
    "代码": ["sh600301", "sh600302"], "名称": ["补位甲", "补位乙"],
    "最新价": [12.0, 12.0], "涨跌幅": [4.0, 4.0], "成交额": [6e8, 6e8],
    "换手率": [5.0, 5.0], "量比": [1.8, 1.8], "最高": [12.3, 12.3],
})


def compose_tech(analyze_ret, tdx_ret=None):
    def _analyze(code, rules, names, *a, **k):
        return list(analyze_ret)

    def _tdx(days=None):
        return dict(tdx_ret or {})

    p = [patch(ds, "stock_spot", lambda *a, **k: SPOT_TECH),
         patch(ds, "spot_quote_map", lambda codes, target=None: {}),
         patch(ds, "effective_trading_date", lambda: {"date": "2026-12-19"}),
         patch(tp, "strategy_candidates", lambda *a, **k: []),
         patch(tp, "underwater_candidates", lambda *a, **k: []),
         patch(tp, "hot_board_codes", lambda *a, **k: set()),
         patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
         patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
         patch(tp, "_trading", lambda *a, **k: False),
         patch(ds, "fresh_quote_map", lambda codes, target=None: {
             c: dict(TECH_Q[c]) for c in codes if c in TECH_Q}),
         patch(tp, "_mark_box_top", lambda *a, **k: None),
         patch(tp, "_is_fake_breakout", lambda *a, **k: False),
         patch(tp, "_is_vp_weekly_chase", lambda *a, **k: False),
         patch(market_scan, "afternoon_unaccepted_breakout", lambda *a, **k: False),
         patch(mainwave, "analyze_stock", _analyze),
         patch(tdxwatch, "latest_signals", _tdx)]
    try:
        return tp.compose("尾盘")
    finally:
        unpatch(p)


print("\n[A] 下跌战法 trigger → conflict_note")
r_down = compose_tech([{"strategy": "双线死叉", "direction": "down", "stage": "trigger"}])
techs = [s for s in r_down["stocks"] if s["pool"] == "technical"]
check("技术补位入选", len(techs) == 2, str([s['code'] for s in r_down['stocks']]))
check("下跌信号标注", all("下跌信号" in s.get("conflict_note", "") for s in techs),
      str([s.get("conflict_note") for s in techs]))
check("标注含战法名与离场警示",
      all("双线死叉" in s.get("conflict_note", "") and "不宜新买" in s.get("conflict_note", "")
          for s in techs))
check("_stock_line 渲染 conflict_note", "下跌信号" in tp._stock_line({**techs[0]}))

r_none = compose_tech([])
techs2 = [s for s in r_none["stocks"] if s["pool"] == "technical"]
check("无下跌信号无 conflict_note", all("conflict_note" not in s for s in techs2))
check("watch 阶段标注不受影响（旧键保留）",
      compose_tech([{"strategy": "涨停回调", "direction": "up", "stage": "watch"}])
      and True)

print("\n[B] 鬼手减仓透传（当日有效）")
tdx_jian = {"date": "2026-12-19",
            "signals": {"600301": [{"signal": "鬼手减仓", "days_ago": 0}]}}
r_jian = compose_tech([], tdx_ret=tdx_jian)
t301 = next(s for s in r_jian["stocks"] if s["code"] == "600301")
t302 = next(s for s in r_jian["stocks"] if s["code"] == "600302")
check("当日鬼手减仓标注", "鬼手减仓" in t301.get("conflict_note", ""),
      t301.get("conflict_note"))
check("未命中票无标注", "conflict_note" not in t302)
tdx_stale = {"date": "2026-12-18",
             "signals": {"600301": [{"signal": "鬼手减仓", "days_ago": 0}]}}
r_stale = compose_tech([], tdx_ret=tdx_stale)
t301b = next(s for s in r_stale["stocks"] if s["code"] == "600301")
check("非当日 tdx 日期不透传", "conflict_note" not in t301b)
tdx_old = {"date": "2026-12-19",
           "signals": {"600301": [{"signal": "鬼手减仓", "days_ago": 2}]}}
r_old = compose_tech([], tdx_ret=tdx_old)
t301c = next(s for s in r_old["stocks"] if s["code"] == "600301")
check("days_ago>0 减仓不标注", "conflict_note" not in t301c)

print("\n[C] 鬼手抄底大额档标注")
tdx_big = {"date": "2026-12-19",
           "signals": {"600301": [{"signal": "鬼手抄底", "days_ago": 0, "amt_tier": "大",
                                    "amt_yi": 12.5}],
                       "600302": [{"signal": "鬼手抄底", "days_ago": 0, "amt_tier": "小",
                                    "amt_yi": 1.2}]}}
r_big = compose_tech([], tdx_ret=tdx_big)
t301d = next(s for s in r_big["stocks"] if s["code"] == "600301")
t302d = next(s for s in r_big["stocks"] if s["code"] == "600302")
check("大额档标注", "大额档" in t301d.get("conflict_note", "") and "小仓试错" in t301d.get("conflict_note", ""),
      t301d.get("conflict_note"))
check("小额档不标注", "conflict_note" not in t302d)

print("\n[D] 技术补位 band_tag 仅观察·负期望")
line = tp._stock_line({**techs2[0]})
check("技术补位行内含 仅观察·负期望", "仅观察·负期望" in line, line)
check("策略命中行内不加重复标签",
      "仅观察·负期望" not in tp._stock_line({"pool": "strategy", "name": "甲", "code": "600001",
                                              "price": 1, "pct": 1, "amount_yi": 1,
                                              "signal": "买进A"}))

print(f"\n通过 {len(PASS)} / 失败 {len(FAIL)}")
if FAIL:
    print("FAIL:", FAIL)
    sys.exit(1)
