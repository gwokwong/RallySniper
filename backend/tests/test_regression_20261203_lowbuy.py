#!/usr/bin/env python3
"""回归：低吸提醒（tailpick.watch / 明日候选→低吸观察→盘中触发）。

场景（全程打桩不联网）：
 1) build_buy_watch：区间=[信号日收盘, 信号日收盘×1.03]、止损=信号日最低
 2) 技术补位票不参与低吸
 3) K线缺失跳过不抛
 4) persist_buy_watch：原子落盘、created=生成日
 5) watch_check：生成日不触发
 6) 非交易时段不触发
 7) 次日盘中回落进区间 → 推「低吸机会」
 8) 重复调用去重（不刷屏）
 9) 跌破止损 → 推「破位放弃」（与进区间可分别各推一次）
10) 高开超区间不提醒
11) scheduler start/refresh 均注册 tailpick_watch 且集合一致
12) 配置开关 tailpick_watch_enabled 默认 True
"""
import json
import re
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock as um

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import pandas as pd

from app import datasource as ds
from app import tailpick as tp
from app import notifications, notifier
from app.config import load_config, AppConfig

TMP = Path(tempfile.mkdtemp(prefix="lowbuy_"))
_results = []
# 固定周五生成、周一生效；不依赖真实时钟、交易日或邮件设置。
TODAY_STR = "20261214"
CREATED_STR = "20261211"
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 14, 10, 0, tzinfo=tz)
tp.datetime = Clock
ds.previous_trading_date = lambda: CREATED_STR
tp.load_config = lambda: AppConfig(notification=[])


def check(name, cond, detail=""):
    _results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def unpatch(ps):
    for p in ps:
        p.stop()


# 打桩：状态文件写进临时目录（不碰真实 data/）
tp.WATCH_FILE = TMP / "tailpick_watch.json"

# ----------------------------- 1. 区间计算 -----------------------------
print("== 1) build_buy_watch 区间口径 ==")
KLINE = pd.DataFrame({          # 最后一条=信号日收盘，作为下一交易日昨收锚
    "date": ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
    "close": [10.0, 10.2, 10.5, 10.4, 10.6, 11.0],
    "high":  [10.5, 10.6, 10.8, 10.7, 10.9, 11.4],
    "low":   [9.8, 10.0, 10.2, 10.1, 10.3, 10.5],
})
STOCKS = [
    {"code": "600001", "name": "甲", "pool": "strategy", "signal": "买进A"},
    {"code": "600002", "name": "乙", "pool": "technical", "signal": "技术补位"},
]
with um.patch.object(ds, "effective_trading_date", lambda: {"date": CREATED_STR}), \
     um.patch.object(ds, "stock_history", lambda code, days=30: KLINE.copy()):
    items = tp.build_buy_watch(STOCKS)
check("仅策略命中票参与", len(items) == 1 and items[0]["code"] == "600001", str(items))
it = items[0]
check("区间下沿=信号日收盘", it["zone_lo"] == 11.0, str(it))
check("区间上沿=信号日收盘×1.03", abs(it["zone_hi"] - 11.33) < 1e-9, str(it))
check("止损=信号日最低", it["stop"] == 10.5, str(it))

# ----------------------------- 3. K线缺失 -----------------------------
print("== 3) K线缺失跳过 ==")
def bad_hist(code, days=30):
    if code == "600001":
        return None
    return KLINE.copy()
with um.patch.object(ds, "stock_history", bad_hist):
    items2 = tp.build_buy_watch([STOCKS[0], {"code": "600003", "name": "丙", "pool": "strategy"}])
check("K线缺失/过短跳过不抛", isinstance(items2, list), str(items2))

# ----------------------------- 4. 落盘 -----------------------------
print("== 4) persist_buy_watch 原子落盘 ==")
with um.patch.object(ds, "stock_history", lambda code, days=30: KLINE.copy()), \
     um.patch.object(ds, "effective_trading_date",
                     lambda now=None: {"date": CREATED_STR, "market_status": "after_hours"}):
    n = tp.persist_buy_watch(STOCKS)
check("落盘条数=策略票数", n == 1, str(n))
st = json.loads(tp.WATCH_FILE.read_text(encoding="utf-8"))
check("created=生成日", st["created"] == CREATED_STR, str(st.get("created")))
check("无 .tmp 残留", not (TMP / "tailpick_watch.json.tmp").exists())

# ----------------------------- 5/6/7/8/9/10. watch_check -----------------------------
print("== 5~10) watch_check 触发矩阵 ==")
TP_NOW = {"date": TODAY_STR, "market_status": "trading"}
ALERTS_SENT = []

def fake_notify(title, body, sigs=None, **kw):
    ALERTS_SENT.append((title, body))

def reset_state():
    st = json.loads(tp.WATCH_FILE.read_text(encoding="utf-8"))
    st["active_date"] = None
    tmp = tp.WATCH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    tmp.replace(tp.WATCH_FILE)
    for item in st["items"]:
        item.pop("events", None)
        item.pop("invalid", None)
    tp._save_watch(st)
    ALERTS_SENT.clear()

def run_check(price):
    reset_state()
    with um.patch.object(ds, "effective_trading_date", lambda now=None: dict(TP_NOW)), \
         um.patch.object(ds, "spot_quote_map", lambda codes: {"600001": {"price": price, "low": price, "quote_time": "20261214100000"}}), \
         um.patch.object(notifications, "add", fake_notify), \
         um.patch.object(notifier, "broadcast",
                         lambda cfg, t, b, s: ALERTS_SENT.append((t, b))):
        return tp.watch_check()

# 5) 生成日不触发
reset_state()
with um.patch.object(ds, "effective_trading_date",
                     lambda now=None: {"date": CREATED_STR, "market_status": "trading"}), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {"600001": {"price": 10.7}}):
    r = tp.watch_check()
check("生成日不触发", not r.get("alerts"), str(r))

# 6) 非交易时段不触发
r = run_check(10.7) if False else None
reset_state()
with um.patch.object(ds, "effective_trading_date",
                     lambda now=None: {"date": TODAY_STR, "market_status": "lunch"}), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {"600001": {"price": 10.7}}):
    r = tp.watch_check()
check("非交易时段不触发", not r.get("alerts"), str(r))

# 7) 回落进区间 → 低吸机会
r = run_check(11.1)
check("进区间推「低吸机会」", len(r["alerts"]) == 1 and r["alerts"][0]["kind"] == "低吸机会",
      str(r["alerts"]))
check("提醒含区间与止损", "11.0~11.33" in str(r["alerts"]) and "10.5" in str(r["alerts"]),
      str(r["alerts"]))

# 8) 去重：第二次调用不再提醒（保留 7) 写入的去重集合，不清空）
with um.patch.object(ds, "effective_trading_date", lambda now=None: dict(TP_NOW)), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {"600001": {"price": 11.1, "low": 11., "quote_time": "20261214100000"}}), \
     um.patch.object(notifications, "add", fake_notify), \
     um.patch.object(notifier, "broadcast", lambda cfg, t, b, s: None):
    r2 = tp.watch_check()
check("重复调用去重", not r2["alerts"], str(r2["alerts"]))

# 9) 跌破止损 → 破位放弃（可独立于进区间各推一次）
reset_state()
with um.patch.object(ds, "effective_trading_date", lambda now=None: dict(TP_NOW)), \
     um.patch.object(ds, "spot_quote_map", lambda codes: {"600001": {"price": 10.2, "low": 10.2, "quote_time": "20261214100000"}}), \
     um.patch.object(notifications, "add", fake_notify), \
     um.patch.object(notifier, "broadcast", lambda cfg, t, b, s: None):
    r3 = tp.watch_check()
check("破位推「低吸·破位放弃」",
      len(r3["alerts"]) == 1 and r3["alerts"][0]["kind"] == "低吸·破位放弃", str(r3["alerts"]))

# 10) 高开超区间不提醒
r4 = run_check(11.5)
check("高于区间不提醒", not r4["alerts"], str(r4["alerts"]))

# ----------------------------- 11. 调度注册 -----------------------------
print("== 11) 调度任务注册 ==")
src = (BACKEND / "app" / "scheduler.py").read_text(encoding="utf-8")
start_src = src[src.index("def start"):src.index("def refresh")]
refresh_src = src[src.index("def refresh"):]
ids = lambda t: set(re.findall(r'id="([a-z0-9_]+)"', t))
check("start 注册 tailpick_watch", "tailpick_watch" in ids(start_src))
check("refresh 注册 tailpick_watch", "tailpick_watch" in ids(refresh_src))
check("start/refresh 任务集合一致", ids(start_src) == ids(refresh_src),
      str(ids(start_src) ^ ids(refresh_src)))

# ----------------------------- 12. 配置开关 -----------------------------
print("== 12) 配置开关 ==")
cfg = load_config()
check("tailpick_watch_enabled 默认 True", getattr(cfg.scan, "tailpick_watch_enabled", None) is True)

# -----------------------------
fails = [x for x in _results if not x[1]]
print(f"\n共 {len(_results)} 项，失败 {len(fails)} 项")
sys.exit(1 if fails else 0)
