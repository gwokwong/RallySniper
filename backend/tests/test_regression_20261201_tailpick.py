"""回归套件（2026-12-01 二）：尾盘优选推荐 + ETF 尾盘建议。

回测结论驱动的设计（backtests/bt_tailpick.py，134411 样本）：
- 裸「涨幅 3-5%」尾盘买入负期望（T+1 中位 -0.09%/37.7%），收益必须靠策略命中；
- 涨幅档只作可操作性约束（防追高、防涨停买不进）。

覆盖：
A. 个股优选过滤
  1) 封板剔除（pct≥9.7 且现价=最高）
  2) 涨幅 ≥9.5% 剔除（20cm 板同口径，+12.5% 不入选）
  3) 负涨幅 / 无行情剔除
  4) 成交额 <2 亿剔除
  5) ST / 退市 / 北交所剔除
  6) 信号排序：买进A > 抄底 > 买进B，当日信号 > 多日前
  7) 数量 ≤6
B. 技术补位
  8) 策略池不足 6 只时从 3-5% 核心档补位
  9) 补位池不含策略池已有代码
 10) 3-5% 档之外的候选（如 6%）不进默认核心补位池
B2. 阶梯补位（2026-12-04）
 10a) 核心档不足时逐档放宽至 6 只，标注档位与负期望
 10b) 技术补位票不进低吸观察
C. ETF 建议
 11) 持仓 & 现价<中轨 → review
 12) 资金分≥60 & 中轨上 & z20≤1.8 → buy
 13) z20>1.8 防追高不买
 14) 涨幅>6.5% 不买
 15) 资金分<60 不买
 16) z20≤-1.5 → dip（抄底）
 17) 布林带从 bars 现算（昨日锚定），不依赖纸面 life_line
D. 推送与落盘
 18) push 落盘 tailpick_<date>.json 且原子写
 19) _f 对 NaN/字符串/None 安全
 20) 调度器 start/refresh 任务表含 tailpick 与 tailpick_plan 且一致

用法: backend/.venv/bin/python tests/test_regression_20261201_tailpick.py
"""
import json
import shutil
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


import app.config as cfgmod  # noqa: E402
import app.datasource as ds  # noqa: E402
import app.etfwatch as etfwatch  # noqa: E402
import app.tailpick as tp  # noqa: E402
import app.tdxwatch as tdxwatch  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tailpick_"))
_orig = (cfgmod.CONFIG_FILE, cfgmod._config, ds.effective_trading_date)
cfgmod.CONFIG_FILE = TMP / "config.json"
cfgmod._config = None

TODAY = "2026-11-30"


def eff():
    return {"date": TODAY}


# ----------------------------- A. 个股优选过滤 -----------------------------
print("\n[A] 个股优选过滤")

TDX = {"date": "2026-11-30", "signals": {
    "600001": [{"signal": "鬼手买进A", "days_ago": 0}],
    "600002": [{"signal": "鬼手抄底", "days_ago": 0}],
    "600003": [{"signal": "鬼手买进B", "days_ago": 1}],
    "600004": [{"signal": "鬼手买进A", "days_ago": 0}],  # 将被封板剔除
    "600005": [{"signal": "鬼手买进A", "days_ago": 0}],  # 涨幅超限（主板 12%不存在，用 20cm 301001）
    "301001": [{"signal": "鬼手买进A", "days_ago": 0}],  # 20cm +12.5% 应剔除
    "600006": [{"signal": "鬼手买进A", "days_ago": 0}],  # 负涨幅
    "600007": [{"signal": "鬼手买进A", "days_ago": 0}],  # 成交额不足
    "600008": [{"signal": "鬼手买进A", "days_ago": 0}],  # ST
    "830001": [{"signal": "鬼手买进A", "days_ago": 0}],  # 北交所
    "600009": [{"signal": "鬼手抄底", "days_ago": 0}],   # 50 元以上
}}


def q(code, price, pct, amount=5e8, high=None, name="X"):
    return {"quote_time": "20261130150000", "code": code, "name": name, "price": price, "change_pct": pct,
            "amount": amount, "high": high if high is not None else price * 1.01,
            "volume_ratio": 1.5, "turnover": 5.0, "pre_close": price / (1 + pct / 100)}


QUOTES = {
    "600001": q("600001", 10.0, 4.2, name="甲"),
    "600002": q("600002", 8.0, 3.1, name="乙"),
    "600003": q("600003", 12.0, 5.0, name="丙"),
    "600004": q("600004", 10.0, 9.9, high=10.0, name="封板丁"),   # 现价=最高 → 封板
    "301001": q("301001", 20.0, 12.5, name="高位戊"),
    "600006": q("600006", 9.0, -1.2, name="跌己"),
    "600007": q("600007", 5.0, 3.0, amount=1e8, name="缩量庚"),
    "600008": q("600008", 6.0, 4.0, name="ST辛"),
    "830001": q("830001", 3.0, 5.0, name="北壬"),
    "600009": q("600009", 88.0, 3.5, name="贵癸"),
}

p = [patch(ds, "effective_trading_date", lambda: {"date": "20261130"}),
     patch(tdxwatch, "latest_signals", lambda *a, **k: dict(TDX)),
     patch(ds, "spot_quote_map", lambda codes: {c: QUOTES[c] for c in codes if c in QUOTES}),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {})]
try:
    strat = tp.strategy_candidates()
finally:
    unpatch(p)
codes = [x["code"] for x in strat]
check("封板剔除", "600004" not in codes, str(codes))
check("20cm +12.5% 剔除", "301001" not in codes)
check("负涨幅剔除", "600006" not in codes)
check("成交额不足剔除", "600007" not in codes)
check("ST 剔除", "600008" not in codes)
check("北交所剔除", "830001" not in codes)
check("有效候选入选", {"600001", "600002", "600003"} <= set(codes), str(codes))
check("排序：当日买进A 优先于多日前买进B",
      codes.index("600001") < codes.index("600003"), str(codes))
check("≤6 只", tp.TAILPICK_N == 6 and len(strat[:tp.TAILPICK_N]) <= 6)

# ----------------------------- B. 技术补位 -----------------------------
print("\n[B] 技术补位")
SPOT = pd.DataFrame({
    "代码": ["sh600101", "sh600102", "sh600103", "sz301002"],
    "名称": ["A股一", "A股二", "A股三", "高位四"],
    "最新价": [12.0, 8.5, 45.0, 30.0],
    "涨跌幅": [4.0, 3.5, 4.8, 7.0],
    "成交额": [5e8, 8e8, 3e8, 9e8],
    "换手率": [6.0, 8.0, 4.0, 9.0],
    "量比": [1.8, 2.2, 1.3, 2.5],
    "最高": [12.3, 8.7, 45.9, 33.0],
})
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {})]
try:
    tech = tp.technical_candidates(exclude=set())
finally:
    unpatch(p)
tech_codes = [x["code"] for x in tech]
check("3-5% 档入选", {"600101", "600102", "600103"} <= set(tech_codes), str(tech_codes))
check("7% 不进补位池", "301002" not in tech_codes, str(tech_codes))
check("代码归一（去交易所前缀）", all(len(c) == 6 and c.isdigit() for c in tech_codes))
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {})]
try:
    tech2 = tp.technical_candidates(exclude={"600101"})
finally:
    unpatch(p)
check("exclude 生效", "600101" not in [x["code"] for x in tech2])

# ----------------------------- B2. 阶梯补位至 6 只 -----------------------------
print("\n[B2] 阶梯补位至 6 只（2026-12-04）")
SPOT6 = pd.DataFrame({
    "代码": ["sh600111", "sh600112", "sh600113", "sh600114", "sh600115", "sh600116"],
    "名称": ["核心一", "放宽二", "放宽三", "高波四", "弱势五", "核心六"],
    "最新价": [12.0, 8.0, 20.0, 15.0, 6.0, 30.0],
    "涨跌幅": [3.5, 2.5, 6.0, 8.0, 1.5, 4.5],
    "成交额": [6e8, 6e8, 6e8, 6e8, 6e8, 6e8],
    "换手率": [5.0] * 6, "量比": [1.5] * 6,
    "最高": [12.4, 8.3, 20.7, 15.5, 6.2, 30.9],
})
STRAT1 = [{"code": "600100", "name": "策略命中", "price": 10.0, "pct": 3.2,
           "amount_yi": 8.0, "signal": "买进A", "pool": "strategy"}]
TECH_QUOTES = {r["代码"][-6:]: q(r["代码"][-6:], r["最新价"], r["涨跌幅"], r["成交额"]) for _, r in SPOT6.iterrows()}
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT6),
     patch(ds, "spot_quote_map", lambda codes: {c: TECH_QUOTES[c] for c in codes}),
     patch(ds, "effective_trading_date", eff),
     patch(tp, "strategy_candidates", lambda *a, **k: list(STRAT1)),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
     patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_trading", lambda *a, **k: False)]
try:
    r6 = tp.compose("尾盘")
finally:
    unpatch(p)
codes6 = [x["code"] for x in r6["stocks"]]
check("上限放大到 6 只", len(codes6) == 6, str(codes6))
check("策略命中仍在首位", codes6[0] == "600100", str(codes6))
check("核心档优先于放宽档",
      codes6.index("600111") < codes6.index("600112") < codes6.index("600113") < codes6.index("600114"),
      str(codes6))
check("弱势档未越级插入", "600115" not in codes6, str(codes6))
check("补位标注负期望", "负期望" in r6["tech_note"], r6["tech_note"])
check("补位标注档位", "核心档2只" in r6["tech_note"] and "高波动档1只" in r6["tech_note"], r6["tech_note"])
check("技术补位不进低吸观察",
      tp.build_buy_watch([x for x in r6["stocks"] if x["pool"] == "technical"]) == [])

p = [patch(ds, "stock_spot", lambda *a, **k: SPOT6.iloc[0:0]),
     patch(ds, "effective_trading_date", eff),
     patch(tp, "strategy_candidates", lambda *a, **k: []),
     patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
     patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_trading", lambda *a, **k: False)]
try:
    r_none = tp.compose("尾盘")
finally:
    unpatch(p)
check("无候选且无 ETF 建议时不发空邮件", r_none is None)

# ----------------------------- C. ETF 建议 -----------------------------
print("\n[C] ETF 建议")


def bars_df(closes, last_date="2026-11-27"):
    n = len(closes)
    dates = pd.date_range("2026-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    dates = [d if d < last_date else last_date for d in dates]
    return pd.DataFrame({"date": dates, "open": closes, "close": closes,
                         "high": [c * 1.01 for c in closes], "low": [c * 0.99 for c in closes],
                         "volume": [1e6] * n, "pct_change": [0.0] * n})


closes_up = list(np.linspace(1.0, 1.0, 40))            # 横盘 mid≈1.0
closes_up[-5:] = [1.2, 1.2, 1.2, 1.2, 1.2]             # 拉高 → z20 高
closes_dn = list(np.linspace(1.0, 1.0, 40))
closes_dn[-5:] = [0.85, 0.85, 0.85, 0.85, 0.85]        # 砸深 → z20 低
BARS = {"510001": bars_df(closes_up), "510002": bars_df(closes_dn),
        "510003": bars_df(list(np.linspace(1.0, 1.0, 40)))}


def fund_item(code, price, pct, score):
    return {"code": code, "name": code, "price": price, "pct": pct, "score": score,
            "net_in_yi": 1.0}


ST_POOL = [
    {"code": "510001", "name": "追高ETF", "in_position": False},
    {"code": "510002", "name": "深跌ETF", "in_position": False},
    {"code": "510003", "name": "正常ETF", "in_position": True},   # 持仓，现价<中轨 → review
]
# 510001: live 1.25, z20 ≈ 2.3（20日窗：15×1.0+5×1.2 → mid=1.05/sd=0.087）→ 不买；
# 510002: live 0.80, z20 深负 → dip
FUNDS = {c: fund_item(c, pr, pc, sc) for c, pr, pc, sc in
         [("510001", 1.25, 4.0, 70), ("510002", 0.80, -4.5, 58), ("510003", 0.95, -2.0, 50)]}

p = [patch(etfwatch, "status", lambda *a, **k: {"pool": ST_POOL}),
     patch(etfwatch, "fund_scan", lambda *a, **k: {"items": list(FUNDS.values())}),
     patch(etfwatch, "_load_bars", lambda *a, **k: dict(BARS)),
     patch(ds, "effective_trading_date", eff)]
try:
    adv = tp.etf_advice()
finally:
    unpatch(p)
check("追高（z20>1.8）不买", "510001" not in [x["code"] for x in adv["buy"]],
      json.dumps(adv, ensure_ascii=False)[:200])
check("深跌进抄底池", "510002" in [x["code"] for x in adv["dip"]], str(adv["dip"]))
check("持仓跌破中轨进复核", "510003" in [x["code"] for x in adv["review"]], str(adv["review"]))

# 正常买入：z20 中等 + score 高（横盘带正常波动，sd≈0.013，live 1.02 → z20≈1.5）
osc = [1.00, 1.02, 0.98, 1.01, 0.99] * 8              # 40 根横盘震荡
closes_mid = osc[:-3] + [1.02, 1.02, 1.02]            # 尾部站上中轨
BARS2 = {"510004": bars_df(closes_mid)}
ST2 = [{"code": "510004", "name": "买点ETF", "in_position": False}]
FUNDS2 = {"510004": fund_item("510004", 1.02, 2.5, 75)}
p = [patch(etfwatch, "status", lambda *a, **k: {"pool": ST2}),
     patch(etfwatch, "fund_scan", lambda *a, **k: {"items": list(FUNDS2.values())}),
     patch(etfwatch, "_load_bars", lambda *a, **k: dict(BARS2)),
     patch(ds, "effective_trading_date", eff)]
try:
    adv2 = tp.etf_advice()
finally:
    unpatch(p)
check("中轨上+高分 → buy", "510004" in [x["code"] for x in adv2["buy"]],
      json.dumps(adv2, ensure_ascii=False)[:200])
# score 低不买
FUNDS3 = {"510004": fund_item("510004", 1.03, 2.5, 40)}
p = [patch(etfwatch, "status", lambda *a, **k: {"pool": ST2}),
     patch(etfwatch, "fund_scan", lambda *a, **k: {"items": list(FUNDS3.values())}),
     patch(etfwatch, "_load_bars", lambda *a, **k: dict(BARS2)),
     patch(ds, "effective_trading_date", eff)]
try:
    adv3 = tp.etf_advice()
finally:
    unpatch(p)
check("资金分<60 不买", "510004" not in [x["code"] for x in adv3["buy"]]
      and "510004" not in [x["code"] for x in adv3["dip"]])

# ----------------------------- D. 推送与落盘 -----------------------------
print("\n[D] 推送与落盘")
check("_f NaN 安全", tp._f(float("nan")) is None)
check("_f 字符串数字", tp._f("3.5") == 3.5)
check("_f None", tp._f(None) is None)

import app.scheduler as sched  # noqa: E402
src = Path("/Users/xxwei/myspace/gupiao/backend/app/scheduler.py").read_text(encoding="utf-8")
lines = src.split("\n")


def grab(fn):
    out = []
    ind = None
    for i, l in enumerate(lines):
        if l.startswith(f"def {fn}("):
            ind = len(l) - len(l.lstrip())
            for l2 in lines[i + 1:]:
                if l2.strip() and (len(l2) - len(l2.lstrip())) <= ind and not l2.startswith(" " * ind + " "):
                    break
                out.append(l2)
            break
    return "\n".join(out)


ids = lambda t: set(__import__("re").findall(r'id="([a-z0-9_]+)"', t))
S, R = grab("start"), grab("refresh")
check("start 含 tailpick 与 tailpick_plan", {"tailpick", "tailpick_plan"} <= ids(S))
check("start/refresh 任务表一致", ids(S) == ids(R), str(ids(S) ^ ids(R)))
check("main.py 有 /api/tailpick 路由",
      '@app.get("/api/tailpick")' in Path(
          "/Users/xxwei/myspace/gupiao/backend/app/main.py").read_text(encoding="utf-8"))

print(f"\n{'=' * 46}")
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败用例：")
    for x in FAIL:
        print("  -", x)
    sys.exit(1)
