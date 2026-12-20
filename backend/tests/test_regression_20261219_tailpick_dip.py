"""回归（2026-12-19）：尾盘优选新增「水下爆量低吸」正期望档。

背景：2026-12-18 尾盘策略命中 0 只，6 只全是负期望技术补位。
水下+爆量(≥2.5×)+站上分时均价：5年320万样本当日 +3.65%/胜率73%，
纯水下 -0.41%/39%（dipwatch 回测口径）。本档独立于 tdx 信号，
策略空窗日也保证有可执行候选；技术补位继续标注负期望且只填剩余名额。

覆盖：
1) 快照初筛：档位 -2%~+1.5%、量比≥2.5、成交额≥2亿、ST/北交所剔除；
2) 腾讯按码复核：VWAP 承接（现价≥分时均价）不过滤不掉；
3) compose 顺序：策略 → 水下低吸 → 技术补位，且代码不重复；
4) push 邮件：标题含「低吸N」，正文含回测依据与当日执行警示；
5) 水下票不进次日低吸观察（仅策略票进）。

用法: backend/.venv/bin/python tests/test_regression_20261219_tailpick_dip.py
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
import app.dipwatch as dipwatch  # noqa: E402
import app.market_scan as market_scan  # noqa: E402
import app.notifications as notifications  # noqa: E402
import app.notifier as notifier  # noqa: E402
import app.tailpick as tp  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tailpick_dip_"))


def q(code, price, pre, vwap_amount, vr, name, volume=300000, high=10.2, low=9.7):
    return {"code": code, "name": name, "price": price, "pre_close": pre,
            "volume": volume, "amount": vwap_amount, "volume_ratio": vr,
            "turnover": 4.2, "high": high, "low": low,
            "quote_time": "20261219143500"}


# 合格票：gain -0.1% / +0.5%，现价站上分时均价，量比≥2.5
GOOD = {
    "600201": q("600201", 9.99, 10.0, 298500000, 3.2, "水下甲", high=10.0),  # vwap 9.95
    "600202": q("600202", 10.05, 10.0, 300000000, 2.8, "水下乙"),  # vwap 10.0
}
BAD = {
    "600203": q("600203", 10.4, 10.0, 312000000, 4.0, "涨幅档外"),  # +4% 不属水下档
    "600204": q("600204", 9.99, 10.0, 298500000, 1.2, "缩量"),      # 量比不足
    "600205": q("600205", 9.80, 10.0, 298500000, 3.0, "无承接"),    # 跌破分时均价
    "600206": q("600206", 9.99, 10.0, 298500000, 3.0, "ST弱"),      # ST
    "830001": q("830001", 9.99, 10.0, 298500000, 3.0, "北交"),      # 北交所
    "600207": q("600207", 9.99, 10.0, 90000000, 3.0, "小额"),       # 成交额<2亿
}

SPOT = pd.DataFrame({
    "代码": ["sh" + c for c in list(GOOD) + list(BAD)],
    "名称": [GOOD[c]["name"] if c in GOOD else BAD[c]["name"] for c in list(GOOD) + list(BAD)],
    "最新价": [GOOD[c]["price"] if c in GOOD else BAD[c]["price"] for c in list(GOOD) + list(BAD)],
    "涨跌幅": [((GOOD[c]["price"] / GOOD[c]["pre_close"] - 1) * 100) if c in GOOD
             else ((BAD[c]["price"] / BAD[c]["pre_close"] - 1) * 100) for c in list(GOOD) + list(BAD)],
    "成交额": [GOOD[c]["amount"] if c in GOOD else BAD[c]["amount"] for c in list(GOOD) + list(BAD)],
    "量比": [GOOD[c]["volume_ratio"] if c in GOOD else BAD[c]["volume_ratio"]
           for c in list(GOOD) + list(BAD)],
})


def quotes(codes):
    merged = {**GOOD, **BAD}
    return {c: dict(merged[c]) for c in codes if c in merged}


print("\n[A] 水下爆量池筛选")
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT),
     patch(ds, "spot_quote_map", quotes)]
try:
    dip_list = tp.underwater_candidates(exclude=set(), limit=6)
finally:
    unpatch(p)
codes = [x["code"] for x in dip_list]
check("合格水下票入选", set(GOOD) <= set(codes), str(codes))
check("涨幅档外剔除", "600203" not in codes)
check("缩量剔除", "600204" not in codes)
check("跌破分时均价剔除", "600205" not in codes)
check("ST剔除", "600206" not in codes)
check("北交所剔除", "830001" not in codes)
check("低成交额剔除", "600207" not in codes)
check("标注池别与信号", all(x["pool"] == "dip" and x["signal"] == "水下爆量低吸" for x in dip_list))
check("按量比降序", dip_list[0]["code"] == "600201", str(codes))

print("\n[B] compose：策略 → 水下低吸 → 技术补位")
SPOT_TECH = pd.DataFrame({
    "代码": ["sh600301", "sh600302"], "名称": ["补位甲", "补位乙"],
    "最新价": [12.0, 8.0], "涨跌幅": [4.0, 3.5], "成交额": [6e8, 6e8],
    "换手率": [5.0, 5.0], "量比": [1.8, 1.8], "最高": [12.3, 8.3],
})
TECH_Q = {c: {"price": 12.0, "change_pct": 4.0, "amount": 6e8,
              "turnover": 5.0, "volume_ratio": 1.8, "quote_time": "20261219143500"}
          for c in ("600301", "600302")}
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT),
     patch(ds, "spot_quote_map", quotes),
     patch(ds, "effective_trading_date", lambda: {"date": "2026-12-19"}),
     patch(tp, "strategy_candidates", lambda *a, **k: [
         {"code": "600100", "name": "策略甲", "price": 10.0, "pct": 4.0,
          "amount_yi": 8.0, "signal": "买进A", "pool": "strategy"}]),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
     patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_trading", lambda *a, **k: False),
     patch(ds, "fresh_quote_map", lambda codes, target=None: {
         c: dict(TECH_Q[c]) for c in codes if c in TECH_Q}),
     patch(tp, "_mark_box_top", lambda *a, **k: None),
     # 隔离放量突破回避（本测试只验证水下低吸档，假代码会命中真实 kline 缓存）
     patch(tp, "_is_fake_breakout", lambda *a, **k: False)]
# 让技术补位只从 SPOT_TECH 取；水下档单独打桩（其自身筛选用上面 A 段验证）
p.append(patch(ds, "stock_spot", lambda *a, **k: SPOT_TECH))
p.append(patch(tp, "underwater_candidates", lambda *a, **k: list(dip_list)))
try:
    r = tp.compose("尾盘")
finally:
    unpatch(p)
order = [x["pool"] for x in r["stocks"]]
check("策略排首位", order[0] == "strategy", str(order))
check("水下低吸紧随策略", order[1:3] == ["dip", "dip"], str(order))
check("技术补位仅填剩余名额", order[3:] == ["technical", "technical"], str(order))
check("代码不重复", len({x["code"] for x in r["stocks"]}) == len(r["stocks"]))
check("计数分层", (r["n_strat"], r["n_dip"], r["n_tech"]) == (1, 2, 2),
      str((r["n_strat"], r["n_dip"], r["n_tech"])))

print("\n[C] 推送正文与次日观察")
sent = {}


def capture(title, body, *args, **kwargs):
    sent["title"] = title
    sent["body"] = body


p = [patch(tp, "compose", lambda *a, **k: dict(r)),
     patch(tp, "STATE_DIR", TMP),
     patch(notifications, "add", capture),
     patch(notifier, "broadcast", lambda *a, **k: None),
     patch(market_scan, "current_scan", lambda *a, **k: ({
         "running": False, "last_scan": "2026-12-19 14:35:00", "outcome": "complete", "ignition": {}}, None))]
try:
    tp.push("尾盘")
finally:
    unpatch(p)
check("标题含低吸档计数", "低吸2" in sent.get("title", ""), sent.get("title", ""))
check("正文含水下低吸回测依据", "水下爆量低吸 2 只" in sent.get("body", "")
      and "胜率73%" in sent.get("body", ""))
check("正文含当日执行警示", "涨停后追次日" in sent.get("body", ""))
check("补位仍标注负期望", "负期望" in sent.get("body", ""))
check("水下票不进次日低吸观察",
      tp.build_buy_watch([x for x in r["stocks"] if x["pool"] in ("dip", "technical")]) == [])

print(f"\n结果: PASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
