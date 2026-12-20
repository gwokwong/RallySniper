"""回归套件（2026-12-01 二）：ETF 尾盘建议并入尾盘优选同一封邮件。

背景：原来 ETF 尾盘建议拆在两封邮件——14:35 尾盘优选（资金分口径）+
14:45 独立预确认邮件（上轨/中轨确认预告口径）。用户要求并入同一封。

覆盖：
A. 合并逻辑
  1) compose 交易时段并入预确认口径（etf_pre 三段齐全）
  2) 非交易时段（15:38 明日候选）不并入——「若收盘守住」措辞收盘后失效
  3) 预确认计算失败不影响主邮件（返回空三段）
B. 无个股仍发邮件
  4) 无个股候选但 ETF 有建议 → compose 不返回 None
  5) 无个股且 ETF 无任何建议 → compose 返回 None
C. push 邮件正文
  6) 个股 0 只时标题与正文不再出现空的个股段
  7) 资金分口径与预确认口径同代码去重（一码一行，备注合并）
  8) 预确认独有代码进入对应段落（上轨买入/中轨卖出/临界观察）
  9) 落盘 json 含 etf_pre
D. 配置与调度
 10) preconfirm_enabled 默认 False（独立邮件停发）
 11) start/refresh 任务表一致，preconfirm 注册由开关门控
 12) etf_preconfirm silent 预览接口不受影响（页面 /api/etf/preconfirm 仍可用）

用法: backend/.venv/bin/python tests/test_regression_20261201_etfmerge.py
"""
import json
import re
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


import app.config as cfgmod  # noqa: E402
import app.datasource as ds  # noqa: E402
import app.etfwatch as etfwatch  # noqa: E402
import app.notifications  # noqa: E402
import app.scheduler as sched  # noqa: E402
import app.tailpick as tp  # noqa: E402
import app.tdxwatch as tdxwatch  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="etfmerge_"))
cfgmod.CONFIG_FILE = TMP / "config.json"
cfgmod._config = None

TODAY = "2026-11-30"
eff = lambda *a, **k: {"date": TODAY}  # noqa: E731


def bars_df(closes):
    n = len(closes)
    dates = pd.date_range("2026-01-01", periods=n, freq="B").strftime("%Y-%m-%d")
    dates = [d if d < "2026-11-27" else "2026-11-27" for d in dates]
    return pd.DataFrame({"date": dates, "open": closes, "close": closes,
                         "high": [c * 1.01 for c in closes],
                         "low": [c * 0.99 for c in closes],
                         "volume": [1e6] * n, "pct_change": [0.0] * n})


# ETF 池：510004 可买（资金分口径）且出现在预确认 buy（去重用）
#        510003 持仓跌破中轨（复核）且出现在预确认 sell（去重用）
osc = [1.00, 1.02, 0.98, 1.01, 0.99] * 8
BARS = {"510004": bars_df(osc[:-3] + [1.02, 1.02, 1.02]),
        "510003": bars_df([1.0] * 40)}
POOL = [{"code": "510004", "name": "买点ETF", "in_position": False},
        {"code": "510003", "name": "持仓ETF", "in_position": True}]
FUNDS = [{"code": "510004", "name": "买点ETF", "price": 1.02, "pct": 2.5,
          "score": 75, "net_in_yi": 1.2},
         {"code": "510003", "name": "持仓ETF", "price": 0.95, "pct": -2.0,
          "score": 50, "net_in_yi": None}]
PRE = {"success": True, "date": TODAY,
       "buy": [("510004", "买点ETF", 1.02, 1.08), ("510005", "上轨ETF", 1.30, 1.28)],
       "sell": [("510003", "持仓ETF", 0.95, 1.00), ("510006", "破位ETF", 0.90, 0.98)],
       "near": [("510007", "临界ETF", 1.00, 1.004, 1.09),
                ("510003", "持仓ETF", 0.95, 1.00, 1.10)]}   # 510003 与 sell 重复，应被剔出 near


def etf_patches():
    return [patch(etfwatch, "status", lambda *a, **k: {"pool": [dict(x) for x in POOL]}),
            patch(etfwatch, "fund_scan", lambda *a, **k: {"items": [dict(x) for x in FUNDS]}),
            patch(etfwatch, "_load_bars", lambda *a, **k: {k: v.copy() for k, v in BARS.items()}),
            patch(etfwatch, "etf_preconfirm", lambda *a, **k: json.loads(json.dumps(PRE))),
            patch(ds, "effective_trading_date", eff)]


# ----------------------------- A. 合并逻辑 -----------------------------
print("\n[A] 合并逻辑")

p = etf_patches() + [patch(tp, "hot_board_codes", lambda *a, **k: set()),
                     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
                     patch(ds, "market_status", lambda *a, **k: {"status": "trading"}),
                     patch(tdxwatch, "latest_signals", lambda *a, **k: {"signals": {}}),
                     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame())]
try:
    r = tp.compose("尾盘")
finally:
    unpatch(p)
check("compose 交易时段并入预确认", r is not None and len(r["etf_pre"]["buy"]) == 2
      and len(r["etf_pre"]["sell"]) == 2 and len(r["etf_pre"]["near"]) == 2,
      json.dumps(r.get("etf_pre") or {}, ensure_ascii=False, default=str)[:200])
check("资金分口径同时给出（可买/复核）",
      "510004" in [x["code"] for x in r["etf"]["buy"]]
      and "510003" in [x["code"] for x in r["etf"]["review"]])

p = etf_patches() + [patch(tp, "hot_board_codes", lambda *a, **k: set()),
                     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
                     patch(ds, "market_status", lambda *a, **k: {"status": "after_hours"}),
                     patch(tdxwatch, "latest_signals", lambda *a, **k: {"signals": {}}),
                     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame())]
try:
    r2 = tp.compose("明日候选")
finally:
    unpatch(p)
check("非交易时段不并入预确认（15:38 明日候选口径）",
      r2["etf_pre"] == {"buy": [], "sell": [], "near": []})

p = [patch(etfwatch, "etf_preconfirm", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net down"))),
     patch(ds, "market_status", lambda *a, **k: {"status": "trading"})]
try:
    pre3 = tp._etf_pre()
finally:
    unpatch(p)
check("预确认计算失败 → 空三段不抛", pre3 == {"buy": [], "sell": [], "near": []})

# ----------------------------- B. 无个股仍发邮件 -----------------------------
print("\n[B] 无个股仍发邮件")

check("无个股但 ETF 有建议 → compose 不为 None", r is not None and r["stocks"] == [])
check("无个股时 tech_note 为空", r["tech_note"] == "")

# 无个股且 ETF 无建议 → None
p = [patch(tp, "hot_board_codes", lambda *a, **k: set()),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
     patch(etfwatch, "status", lambda *a, **k: {"pool": []}),
     patch(etfwatch, "etf_preconfirm", lambda *a, **k: {"success": True, "buy": [], "sell": [], "near": []}),
     patch(tdxwatch, "latest_signals", lambda *a, **k: {"signals": {}}),
     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame()),
     patch(ds, "market_status", lambda *a, **k: {"status": "trading"}),
     patch(ds, "effective_trading_date", eff)]
try:
    r3 = tp.compose("尾盘")
finally:
    unpatch(p)
check("个股与 ETF 全空 → compose 返回 None", r3 is None)

# ----------------------------- C. push 邮件正文 -----------------------------
print("\n[C] push 邮件正文")

pushed = []
fake_cfg = type("C", (), {})()
fake_cfg.notification = None
TP_STATE = TMP / "state"
tp.STATE_DIR = TP_STATE
TP_STATE.mkdir(parents=True, exist_ok=True)

p = etf_patches() + [patch(tp, "hot_board_codes", lambda *a, **k: set()),
                     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
                     patch(ds, "market_status", lambda *a, **k: {"status": "trading"}),
                     patch(tdxwatch, "latest_signals", lambda *a, **k: {"signals": {}}),
                     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame()),
                     patch(tp, "load_config", lambda: fake_cfg),
                     patch(tp.notifications, "add", lambda *a, **k: pushed.append((a[0], a[1])))]
try:
    rr = tp.push("尾盘")
finally:
    unpatch(p)

check("push 成功", rr.get("success") is True, str(rr)[:200])
title, body = pushed[0]
check("标题含四段计数", "个股 策略0+低吸0+补位0 只" in title and "临界 1" in title, title)
check("正文无空个股段", "【个股优选" not in body)
check("预确认独有买入候选入正文", "510005" in body and "收盘守住→今晚确认买入" in body)
check("预确认独有卖出复核入正文", "510006" in body and "收盘不收回→今晚确认卖出" in body)
check("临界观察入正文（重复码已剔）",
      "510007" in body and "±0.5% 临界" in body and body.count("510003") == 1)
check("两口径同代码去重：510004 一行且备注合并",
      body.count("510004") == 1 and "已站上上轨1.080" in body)
check("落盘 json 含 etf_pre",
      "etf_pre" in json.loads((TP_STATE / f"tailpick_{TODAY}.json").read_text(encoding="utf-8")))

# ----------------------------- D. 配置与调度 -----------------------------
print("\n[D] 配置与调度")

check("preconfirm_enabled 默认 False", cfgmod.EtfConfig().preconfirm_enabled is False)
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


S, R = grab("start"), grab("refresh")
ids = lambda t: set(re.findall(r'id="([a-z0-9_]+)"', t))  # noqa: E731
check("start/refresh 任务表一致", ids(S) == ids(R), str(ids(S) ^ ids(R)))
check("preconfirm 注册由 preconfirm_enabled 门控",
      "preconfirm_enabled" in S and "preconfirm_enabled" in R)
check("tailpick 两任务仍在表", {"tailpick", "tailpick_plan"} <= ids(S))

# 页面预览接口不受影响
check("main.py 保留 /api/etf/preconfirm 预览路由",
      '@app.get("/api/etf/preconfirm")' in Path(
          "/Users/xxwei/myspace/gupiao/backend/app/main.py").read_text(encoding="utf-8"))

print(f"\n{'=' * 46}")
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败用例：")
    for x in FAIL:
        print("  -", x)
    sys.exit(1)
