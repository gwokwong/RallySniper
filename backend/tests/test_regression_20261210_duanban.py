"""回归套件（2026-12-10）：断板弱转强（duanbanwatch）。

回测依据（backtests/bt_duanban_fanbao.py，5 年 55,587 断板事件）：
- 断板日尾盘买入证伪（连板≥2 -1.41%/38.2%，分年全负）——不接入买入提醒；
- 次日竞价弱转强为唯一正期望入口：高开≥5 秒板档 77%/79.3%（n=222），
  高开2~5 主档 33.8%/+1.23%/50.1%（n=639，6 年份 5 正 1 平）。

覆盖：
A. refresh 登记名单
  1) 昨日涨停池 streak≥2 才参与（streak=1 剔除）
  2) 今日继续封板剔除（未断板）
  3) 成交额 <2 亿 / ST / 北交所剔除
  4) 断板日收盘位置分桶标注（含跌停）
  5) 原子落盘（无 .tmp 残留）
B. auction_check 竞价分层
  6) gap≥5 → 秒板档；2~5 → 主档；0~2 → 观察；低开不提醒
  7) 同日去重（第二次调用为空）
  8) 生成日不触发；名单过期不触发
  9) 推送走通知+邮件双通道（开关开启时）
C. 配置与调度
 10) duanban_watch_enabled 默认 True
 11) start/refresh 任务表含 duanban_refresh 与 duanban_auction 且一致

用法: backend/.venv/bin/python tests/test_regression_20261210_duanban.py
"""
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import mock as um

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import pandas as pd

import app.config as cfgmod
from app import datasource as ds
from app import duanbanwatch as dw
from app import notifications, notifier

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


TMP = Path(tempfile.mkdtemp(prefix="duanban_"))
cfgmod.CONFIG_FILE = TMP / "config.json"
cfgmod._config = None
dw.WATCH_FILE = TMP / "duanban_watch.json"

EFF = {"date": "2026-12-10", "session_date": "20261210", "market_status": "trading"}
PREV = "2026-12-09"

POOL = [
    {"code": "600001", "name": "甲", "streak": 3},
    {"code": "600002", "name": "乙", "streak": 2},
    {"code": "600003", "name": "丙", "streak": 1},   # 首板，不参与
    {"code": "600004", "name": "丁", "streak": 2},   # 成交额不足
    {"code": "600005", "name": "ST戊", "streak": 2},  # ST
    {"code": "600006", "name": "己", "streak": 2},   # 跌停断板
]
Q_REFRESH = {
    "600001": {"name": "甲", "price": 10.15, "change_pct": 1.5, "amount": 6e8, "high": 10.4},
    "600002": {"name": "乙", "price": 11.0, "change_pct": 9.9, "amount": 6e8, "high": 11.0},
    "600004": {"name": "丁", "price": 8.0, "change_pct": 3.0, "amount": 1e8, "high": 8.3},
    "600005": {"name": "ST戊", "price": 5.0, "change_pct": 2.0, "amount": 6e8, "high": 5.2},
    "600006": {"name": "己", "price": 9.01, "change_pct": -9.9, "amount": 6e8, "high": 10.0},
}
for q in Q_REFRESH.values():
    q.update(pre_close=q["price"] / (1 + q["change_pct"] / 100), quote_time="20261210150000")
KLINE = pd.DataFrame({"volume": [1e6] * 6})

# ----------------------------- A. refresh -----------------------------
print("[A] refresh 登记名单")
got_prev = {}
with um.patch.object(ds, "effective_trading_date", lambda now=None: dict(EFF)), \
     um.patch.object(ds, "previous_trading_date", lambda: PREV), \
     um.patch.object(ds, "limit_up_pool_detail",
                     lambda d, ttl=3600: (got_prev.setdefault("d", d), list(POOL))[1]), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {c: Q_REFRESH[c] for c in codes if c in Q_REFRESH}), \
     um.patch.object(ds, "stock_history", lambda code, days=10: KLINE.copy()):
    r = dw.refresh()
check("登记成功", r.get("success") is True and r.get("kept") == 2, str(r))
check("传给涨停池的是前一交易日", got_prev.get("d") == PREV, str(got_prev))
state = json.loads(dw.WATCH_FILE.read_text(encoding="utf-8"))
codes = {x["code"] for x in state["items"]}
check("断板入选：600001/600006", codes == {"600001", "600006"}, str(codes))
check("连板数来自昨日池", {x["code"]: x["streak"] for x in state["items"]} == {"600001": 3, "600006": 2})
check("收盘位置分桶", {x["code"]: x["close_bucket"] for x in state["items"]}
      == {"600001": "0~+2", "600006": "跌停"}, str(state["items"]))
check("封板未断板剔除", "600002" not in codes)
check("无 .tmp 残留", not (TMP / "duanban_watch.json.tmp").exists())
check("名单日期=今日", state["date"] == "2026-12-10" and state["prev_pool"] == PREV)

# ----------------------------- B. auction_check -----------------------------
print("\n[B] auction_check 竞价分层")
state = json.loads(dw.WATCH_FILE.read_text(encoding="utf-8"))
state["items"].append({"code": "600007", "name": "庚", "streak": 2,
                       "close_bucket": "-2~0", "close_pct": -1.0})
state["items"].append({"code": "600008", "name": "辛", "streak": 2,
                       "close_bucket": "-2~0", "close_pct": -1.0})
dw._save(state)
Q_AUCTION = {
    "600001": {"price": 10.66, "pre_close": 10.15},   # +5.02% → 秒板档
    "600006": {"price": 9.28, "pre_close": 9.01},     # +3.00% → 主档
    "600007": {"price": 10.30, "pre_close": 10.15},   # +1.48% → 观察
    "600008": {"price": 9.90, "pre_close": 10.15},    # 低开 → 不提醒
}
SENT = []


def fake_notify(title, body, sigs=None, **kw):
    SENT.append((title, body))


for q in Q_AUCTION.values():
    q.update(open=q["price"], quote_time="20261211092500")
AUCTION_EFF = {"date": "2026-12-10", "session_date": "20261211", "market_status": "pre_open"}   # 次日竞价
with um.patch.object(ds, "datetime", wraps=datetime) as clock, \
     um.patch.object(ds, "effective_trading_date", lambda now=None: dict(AUCTION_EFF)), \
     um.patch.object(ds, "previous_trading_date", lambda: "2026-12-10"), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {c: Q_AUCTION[c] for c in codes if c in Q_AUCTION}), \
     um.patch.object(notifications, "add", fake_notify), \
     um.patch.object(notifier, "broadcast", lambda cfg, t, b, s: SENT.append((t, b))):
    clock.now.return_value = datetime(2026, 12, 11, 9, 27)
    r1 = dw.auction_check(push=True)
kinds = {a["code"]: a["kind"] for a in r1["alerts"]}
check("秒板档（gap≥5）", kinds.get("600001") == "弱转强·秒板档", str(r1["alerts"]))
check("主档（gap 2~5）", kinds.get("600006") == "弱转强·主档", str(kinds))
check("观察档（gap 0~2）", kinds.get("600007") == "弱转强·观察", str(kinds))
check("低开不提醒", "600008" not in kinds, str(kinds))
check("推送含通知与邮件", len(SENT) >= 2, str(len(SENT)))
with um.patch.object(ds, "datetime", wraps=datetime) as clock, \
     um.patch.object(ds, "effective_trading_date", lambda now=None: dict(AUCTION_EFF)), \
     um.patch.object(ds, "previous_trading_date", lambda: "2026-12-10"), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {c: Q_AUCTION[c] for c in codes if c in Q_AUCTION}):
    clock.now.return_value = datetime(2026, 12, 11, 9, 27)
    r2 = dw.auction_check(push=False)
check("同日去重", not r2["alerts"], str(r2["alerts"]))
with um.patch.object(ds, "effective_trading_date", lambda now=None: dict(EFF)), \
     um.patch.object(ds, "previous_trading_date", lambda: "2026-12-09"):
    r3 = dw.auction_check(push=False)
check("生成日不触发", r3.get("reason") == "生成日不触发", str(r3))
with um.patch.object(ds, "datetime", wraps=datetime) as clock, \
     um.patch.object(ds, "effective_trading_date", lambda now=None: dict(AUCTION_EFF)), \
     um.patch.object(ds, "previous_trading_date", lambda: "2026-12-08"):
    r4 = dw.auction_check(push=False)
check("名单过期不触发", r4.get("reason") == "观察名单过期", str(r4))

# ----------------------------- C. 配置与调度 -----------------------------
print("\n[C] 配置与调度")
check("duanban_watch_enabled 默认 True",
      getattr(cfgmod.load_config().scan, "duanban_watch_enabled", False) is True)

from app import scheduler as sch  # noqa: E402


def _job_table(sched) -> set:
    return {j.id for j in sched.get_jobs()}


sch.stop()
sch.start()
t_start = _job_table(sch._scheduler)
try:
    sch.refresh()
    ok_refresh = True
except Exception as exc:  # noqa: BLE001
    ok_refresh = False
    print(f"      refresh 抛异常: {type(exc).__name__}: {exc}")
t_refresh = _job_table(sch._scheduler)
sch.stop()
check("start 注册 duanban_refresh/duanban_auction",
      {"duanban_refresh", "duanban_auction"} <= t_start, str(sorted(t_start)))
check("refresh 幂等", ok_refresh)
check("refresh 后任务集合一致", t_start == t_refresh)

print(f"\n共 {len(PASS) + len(FAIL)} 项：PASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("失败用例：")
    for f in FAIL:
        print(f"  - {f}")
sys.exit(1 if FAIL else 0)
