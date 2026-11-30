"""回归套件（2026-11-30 四）：功能收尾与口径修正。

覆盖：
A. 资金异动口径（同花顺全单净额曾被标成"主力"）
  1) 四档可用时标签为"主力"，flow_source=eastmoney_four_tier
  2) 四档可用但筛完为空时不降级（不得回头调 individual_fund_flow）
  3) 四档不可用时降级，标签改"主动"（不得再出现"主力"）
  4) 一字板（现价=最高=最低）标记 sealed，避免 81% 净占比被误读
B. 个股异动取数路径（曾为 6 只自选拉全市场 5580 行）
  5) watchlist_only 时按码取行情，不触发全市场快照
  6) 全市场路径结果上限 200 条
  7) 按码快照缺量比/换手/涨速时不抛异常
C. 预确认接通（etf_preconfirm 曾是孤儿函数；2026-12-01 起并入尾盘优选邮件）
  8) preconfirm 默认停发，注册由 preconfirm_enabled 门控
  9) silent=True 只算不推
 10) etf 未启用时返回 error 而非抛异常
D. 时点可配
 11) sentiment_panel 读 cfg.scan.sentiment_panel_time，源码不再有 hour=15/minute=18 硬编码

用法: backend/.venv/bin/python tests/test_regression_20261130_polish.py
"""
import re
import sys

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import pandas as pd  # noqa: E402

import app.analyzer as analyzer  # noqa: E402
import app.datasource as ds  # noqa: E402
import app.etfwatch as etfwatch  # noqa: E402
from app.config import default_config  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


def patch(obj, attr, value):
    """替换模块属性并记录原值，用于后续还原。"""
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    return (obj, attr, old)


def unpatch(items):
    for obj, attr, old in items:
        setattr(obj, attr, old)


def failed(raises=True):
    def _boom(*a, **k):
        if raises:
            raise AssertionError("不应调用")
        return None
    return _boom


# ----------------------------- A. 资金异动口径 -----------------------------

print("\n[A] 资金异动口径")

rules = default_config().rules
rules.fund_flow_amount = 5e7

FLOW_OK = {"600000": {"code": "600000", "name": "浦发银行", "prime_net": 2.4e8,
                      "cost20_gap": 6.2, "date": "2026-11-30"}}
QUOTE_OK = {"600000": {"code": "600000", "amount": 20e8, "price": 10.0,
                       "high": 10.5, "low": 9.8, "name": "浦发银行"}}

# 1) 四档可用 → "主力"
p = [patch(ds, "stock_flow_map", lambda *a, **k: FLOW_OK),
     patch(ds, "spot_quote_map", lambda *a, **k: QUOTE_OK),
     patch(ds, "individual_fund_flow", failed())]
try:
    r = analyzer.fund_flow_anomalies(rules, ["600000"])
finally:
    unpatch(p)
check("四档可用 → 标签为「主力」", bool(r) and "主力" in r[0]["signal"], str(r[:1]))
check("四档可用 → flow_source 正确", bool(r) and r[0].get("flow_source") == "eastmoney_four_tier")
check("四档可用 → 净占比按成交额算", bool(r) and r[0]["net_pct"] == 12.0, str(r and r[0]["net_pct"]))

# 2) 四档可用但低于阈值 → 返回空，且不降级
p = [patch(ds, "stock_flow_map", lambda *a, **k: {
        "600000": {"code": "600000", "prime_net": 1e7, "name": "浦发银行"}}),
     patch(ds, "spot_quote_map", lambda *a, **k: QUOTE_OK),
     patch(ds, "individual_fund_flow", failed())]
try:
    r2 = analyzer.fund_flow_anomalies(rules, ["600000"])
finally:
    unpatch(p)
check("四档可用但无命中 → 返回空且不降级", r2 == [], str(r2))

# 3) 四档不可用 → 降级，标签改「主动」
THS = pd.DataFrame({
    "股票代码": ["600000"], "股票简称": ["浦发银行"],
    "流入资金": ["12.0亿"], "流出资金": ["9.6亿"],
    "净额": ["2.4亿"], "成交额": ["20.0亿"],
})
p = [patch(ds, "stock_flow_map", lambda *a, **k: {}),
     patch(ds, "individual_fund_flow", lambda *a, **k: THS)]
try:
    r3 = analyzer.fund_flow_anomalies(rules, ["600000"])
finally:
    unpatch(p)
check("降级 → 有结果", bool(r3), str(r3[:1]))
check("降级 → 标签为「主动」", bool(r3) and "主动" in r3[0]["signal"], str(r3 and r3[0]["signal"]))
check("降级 → 文案不得称「主力」", all("主力" not in x["signal"] for x in r3), str(r3))
check("降级 → flow_source=active_sides", bool(r3) and r3[0].get("flow_source") == "active_sides")

# 4) 一字板标记
p = [patch(ds, "stock_flow_map", lambda *a, **k: FLOW_OK),
     patch(ds, "spot_quote_map", lambda *a, **k: {
         "600000": {"amount": 1.33e8, "price": 16.8, "high": 16.8, "low": 16.8}})]
try:
    r4 = analyzer.fund_flow_anomalies(rules, ["600000"])
finally:
    unpatch(p)
check("一字板 → sealed=True", bool(r4) and r4[0].get("sealed") is True, str(r4[:1]))

# ----------------------------- B. 个股异动取数 -----------------------------

print("\n[B] 个股异动取数路径")

rules2 = default_config().rules
rules2.watchlist_only = True

Q = {"600000": {"name": "浦发银行", "price": 10.0, "change_pct": 9.9,
                "volume_ratio": 3.2, "turnover": 8.0,
                "high": 10.5, "low": 9.2, "pre_close": 9.1, "amount": 5e8},
     "600001": {"name": "缺字段", "price": 5.0, "change_pct": 5.0,
                "volume_ratio": None, "turnover": None,
                "high": None, "low": None, "pre_close": None, "amount": None}}

# 5) 自选路径不碰全市场快照
p = [patch(ds, "spot_quote_map", lambda *a, **k: Q),
     patch(ds, "stock_spot", failed())]
try:
    b1 = analyzer.stock_anomalies(rules2, ["600000", "600001"])
finally:
    unpatch(p)
check("自选路径不触发全市场快照", len(b1) >= 1, str(len(b1)))
check("自选路径涨幅命中", any(x["code"] == "600000" for x in b1), str([x["code"] for x in b1]))
check("缺字段标的缺量比也不抛", all(isinstance(x.get("volume_ratio"), float) for x in b1))

# 6) 全市场路径上限
big = pd.DataFrame({
    "代码": [f"{600000 + i}" for i in range(300)],
    "名称": ["股"] * 300,
    "最新价": [10.0] * 300,
    "涨跌幅": [9.9] * 300,
    "量比": [3.0] * 300,
    "换手率": [8.0] * 300,
    "振幅": [9.0] * 300,
    "成交额": [1e8] * 300,
    "涨速": [0.0] * 300,
})
rules3 = default_config().rules
rules3.watchlist_only = False
p = [patch(ds, "stock_spot", lambda *a, **k: big)]
try:
    b2 = analyzer.stock_anomalies(rules3, None)
finally:
    unpatch(p)
check("全市场结果上限 200 条", len(b2) == 200, f"len={len(b2)}")

# ----------------------------- C. 预确认接通 -----------------------------

print("\n[C] 预确认接通")

src = open("/Users/xxwei/myspace/gupiao/backend/app/scheduler.py", encoding="utf-8").read()
lines = src.split("\n")


def grab(fn: str) -> str:
    out, ind = [], None
    for i, l in enumerate(lines):
        if l.startswith(f"def {fn}("):
            ind = len(l) - len(l.lstrip())
            for l2 in lines[i + 1:]:
                if l2.strip() and (len(l2) - len(l2.lstrip())) <= ind and not l2.startswith(" " * ind + " "):
                    break
                out.append(l2)
            break
    return "\n".join(out)


S, R = grab("start"), grab("refresh")
ids = lambda t: set(re.findall(r'id="([a-z0-9_]+)"', t))
# 2026-12-01 起 ETF 预确认并入 14:35 尾盘优选邮件，独立 14:45 邮件默认停发
check("preconfirm 默认停发（并入尾盘优选邮件）", default_config().etf.preconfirm_enabled is False)
check("preconfirm 注册由 preconfirm_enabled 门控",
      "preconfirm_enabled" in S and "preconfirm_enabled" in R)
check("start/refresh 任务集合一致", ids(S) == ids(R), str(ids(S) ^ ids(R)))

# 9) silent 模式不推送
etf_cfg = default_config()
etf_cfg.etf.enabled = True
bars = {"159326": pd.DataFrame({
    "date": [f"2026-11-{i:02d}" for i in range(1, 22)],
    "close": [1.0] * 21,
})}
pushes = []
p = [patch(etfwatch, "load_config", lambda: etf_cfg),
     patch(etfwatch, "spot_map", lambda *a, **k: {"159326": {"price": 1.10, "name": "有色"}}),
     patch(etfwatch, "_load_bars", lambda *a, **k: bars),
     patch(etfwatch, "_pool_codes", lambda *a, **k: [("159326", "有色")]),
     patch(etfwatch, "_held_codes", lambda *a, **k: set()),
     patch(etfwatch, "_load_state", lambda *a, **k: {}),
     patch(etfwatch.ds, "effective_trading_date", lambda *a, **k: {"date": "20261130"}),
     patch(etfwatch.notifications, "add", lambda *a, **k: pushes.append(a))]
try:
    pc = etfwatch.etf_preconfirm(silent=True)
finally:
    unpatch(p)
check("silent=True → 不推通知", pushes == [], str(pushes[:1]))
check("silent=True → 仍算出买入候选", len(pc.get("buy") or []) == 1, str(pc.get("buy")))

# 10) 未启用
etf_off = default_config()
etf_off.etf.enabled = False
p = [patch(etfwatch, "load_config", lambda: etf_off)]
try:
    pc2 = etfwatch.etf_preconfirm(silent=True)
finally:
    unpatch(p)
check("未启用 → 返回 error 不抛", pc2.get("success") is False and "error" in pc2, str(pc2))

# ----------------------------- D. 时点可配 -----------------------------

print("\n[D] 时点可配")

cfg = default_config()
check("sentiment_panel_time 默认 15:18", cfg.scan.sentiment_panel_time == "15:18", cfg.scan.sentiment_panel_time)
check("start 读配置而非硬编码", 'cfg.scan.sentiment_panel_time' in S)
check("refresh 读配置而非硬编码", 'cfg.scan.sentiment_panel_time' in R)
check("源码无 hour=15, minute=18 硬编码", "hour=15, minute=18" not in src)

cfg.scan.sentiment_panel_time = "15:05"
check("可改为自定义时点", cfg.scan.sentiment_panel_time == "15:05")

# ----------------------------- E. 板块兜底与字段 -----------------------------

print("\n[E] 板块兜底与字段完整性")

THS_BOARD = pd.DataFrame({
    "序号": [1, 2],
    "板块": ["半导体", "银行"],
    "涨跌幅": [7.56, -1.2],
    "上涨家数": [188, 3],
    "下跌家数": [2, 40],
    "领涨股": ["华海诚科", "招商银行"],
    "领涨股-涨跌幅": [20.0, 1.1],
})

# 东财返回空 → 必须继续尝试同花顺（旧实现只在“函数存在”层面选，不会回退）
import app.datasource as dsmod  # noqa: E402

p = [patch(dsmod, "find_function", lambda name: [name]),
     patch(dsmod, "_safe_call",
           lambda fn, *a, **k: pd.DataFrame() if str(fn).endswith("_em") else THS_BOARD)]
try:
    bd = dsmod._board_any("stock_board_industry_name_em", "stock_board_industry_summary_ths")
finally:
    unpatch(p)
check("东财空 → 回退同花顺", bd is not None and len(bd) == 2, str(None if bd is None else len(bd)))

rules4 = default_config().rules
p = [patch(ds, "industry_boards", lambda *a, **k: THS_BOARD)]
try:
    ov = analyzer.sector_board_overview(rules4, "行业")
finally:
    unpatch(p)
check("同花顺「板块」列可解析", bool(ov) and ov[0]["board_name"] == "半导体", str(ov[:1]))
check("同花顺「领涨股」可解析", bool(ov) and ov[0]["leader"] == "华海诚科", str(ov[:1]))
check("leader_pct 有返回（页面在用）", bool(ov) and ov[0]["leader_pct"] == 20.0, str(ov[:1]))
check("上涨/下跌家数解析", bool(ov) and ov[0]["up_count"] == 188 and ov[0]["down_count"] == 2)
check("按涨跌幅降序", [x["change_pct"] for x in ov] == [7.56, -1.2], str([x["change_pct"] for x in ov]))

# ----------------------------- 汇总 -----------------------------

print("\n" + "=" * 46)
print(f"===== 通过 {len(PASS)} / {len(PASS) + len(FAIL)} =====")
if FAIL:
    for f in FAIL:
        print("  FAILED:", f)
    sys.exit(1)
