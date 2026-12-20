"""回归（2026-12-20）：「等确认不等便宜」回测结论落地。

背景：reports/zt_pullback_fanbao_confirm.py 对照回测（5年全市场、严格T+1、双段）：
- 等放量反包确认 T+2 46.5%/+0.24%（验证段）＞ 提前潜伏 45.4%/−0.00% ＞ 盲追涨停次日；
- 反包确认后持有期快速衰减：T+3 −0.25%、T+5 −0.91% → 确认后只能 T+2 复核离场；
- 「反包后缩量回踩加仓」证伪（41.8%/−0.44%）。

落地三件事：
1) 尾盘邮件技术补位段写明回测依据——未出现反包确认前只观察不动手；
2) 技术补位票若主升浪上涨战法处于 watch（观察中）阶段 → 行内标注"待反包确认（未确认不买）"；
3) 洗盘反包 trigger 信号附"离场纪律：T+2 收盘为最优复核兑现点"。

用法: backend/.venv/bin/python tests/test_regression_20261220_fanbao_confirm.py
"""
import inspect
import sys
import tempfile
from pathlib import Path

import numpy as np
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
import app.notifications as notifications  # noqa: E402
import app.notifier as notifier  # noqa: E402
import app.tailpick as tp  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="fanbao_confirm_"))

# ---------------- [A] 邮件话术：等确认不等便宜 ----------------
print("\n[A] 技术补位段回测依据")
src_push = inspect.getsource(tp.push)
check("话术含『等放量反包确认』", "等放量反包确认" in src_push)
check("话术含提前潜伏回测数字", "T+2 -0.00%" in src_push)

TECH_Q = {c: {"price": 12.0, "change_pct": 4.0, "amount": 6e8,
              "turnover": 5.0, "volume_ratio": 1.8, "quote_time": "20261219143500"}
          for c in ("600301", "600302")}
SPOT_TECH = pd.DataFrame({
    "代码": ["sh600301", "sh600302"], "名称": ["补位甲", "补位乙"],
    "最新价": [12.0, 12.0], "涨跌幅": [4.0, 4.0], "成交额": [6e8, 6e8],
    "换手率": [5.0, 5.0], "量比": [1.8, 1.8], "最高": [12.3, 12.3],
})


def compose_tech(analyze_ret):
    def _analyze(code, rules, names, *a, **k):
        return list(analyze_ret)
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
         patch(tp.mainwave, "analyze_stock", _analyze)]
    try:
        return tp.compose("尾盘")
    finally:
        unpatch(p)

print("\n[B] 技术补位票 watch 阶段标注")
r_watch = compose_tech([{"strategy": "涨停回调", "direction": "up", "stage": "watch"}])
techs = [s for s in r_watch["stocks"] if s["pool"] == "technical"]
check("技术补位入选", len(techs) == 2, str([s['code'] for s in r_watch['stocks']]))
check("watch 阶段打上待确认标注",
      all("待反包确认" in s.get("fanbao_note", "") for s in techs),
      str([s.get("fanbao_note") for s in techs]))
check("标注含战法名", all("涨停回调" in s.get("fanbao_note", "") for s in techs))
check("_stock_line 渲染标注",
      "待反包确认" in tp._stock_line({**techs[0]}))

r_plain = compose_tech([])
techs2 = [s for s in r_plain["stocks"] if s["pool"] == "technical"]
check("无 watch 信号不打标注",
      all("fanbao_note" not in s for s in techs2))

# ---------------- [C] 洗盘反包 trigger 附离场纪律 ----------------
print("\n[C] 洗盘反包信号离场纪律")
n_days = 46
closes = [10.00 if i % 2 == 0 else 10.01 for i in range(n_days)]
closes[43] = 9.20          # 洗盘日 -8%
closes[44] = 9.22          # 昨日微涨（非涨停）
closes[45] = 10.14         # 今日涨停反包（10.14 = round(9.22*1.1, 2)）
pcts = [0.0] + [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, n_days)]
pcts[43] = -8.0
rows = []
for i in range(n_days):
    c = closes[i]
    hi = 10.14 if i == 45 else round(c + 0.05, 3)
    lo = round(c - 0.05, 3) if i != 43 else 9.15
    op = round(c - 0.01, 3)
    vol = 3e6 if i == 45 else 1e6
    rows.append({"date": f"2026-{10 + i // 22:02d}-{1 + i % 22:02d}",
                 "open": op, "close": c, "high": hi, "low": lo,
                 "volume": vol, "turnover": 5.0,
                 "amount": c * vol * 100, "pct_change": round(pcts[i], 3)})
DF = pd.DataFrame(rows)

p = [patch(ds, "stock_history", lambda code, *a, **k: DF.copy())]
try:
    sigs = mainwave.analyze_stock("600519", {}, {"600519": "测试股"})
finally:
    unpatch(p)
wash = [s for s in sigs if s["strategy"] == "洗盘反包"]
check("洗盘反包触发且为 trigger 阶段",
      len(wash) == 1 and wash[0].get("stage") == "trigger",
      str([(s['strategy'], s.get('stage')) for s in sigs]))
check("信号附 T+2 离场纪律",
      any("T+2" in x and "复核" in x for x in wash[0]["reasons"]),
      str(wash[0]["reasons"]))
check("触发信号为上涨方向", wash[0].get("direction") == "up")

# ---------------- [D] 推送正文 ----------------
print("\n[D] 尾盘邮件正文")
sent = {}


def capture(title, body, *args, **kwargs):
    sent["title"] = title
    sent["body"] = body


p = [patch(tp, "compose", lambda *a, **k: r_watch),
     patch(tp, "STATE_DIR", TMP),
     patch(notifications, "add", capture),
     patch(notifier, "broadcast", lambda *a, **k: None),
     patch(market_scan, "current_scan", lambda *a, **k: ((
         {"running": False, "last_scan": "2026-12-19 14:35:00",
          "outcome": "complete", "ignition": {}}), None))]
try:
    tp.push("尾盘")
finally:
    unpatch(p)
check("正文含等确认话术", "等放量反包确认" in sent.get("body", ""))
check("正文含潜伏回测数字", "T+2 -0.00%" in sent.get("body", ""))
check("正文含待确认标注", "待反包确认" in sent.get("body", ""))

print(f"\n通过 {len(PASS)} / 失败 {len(FAIL)}")
if FAIL:
    print("FAIL:", FAIL)
    sys.exit(1)
