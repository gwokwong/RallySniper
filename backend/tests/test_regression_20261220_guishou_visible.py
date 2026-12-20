"""回归（2026-12-20）：鬼手抄底信号在尾盘优化里显式出现。

用户反馈「鬼手抄底指标要在尾盘优化里给我出现」。诊断：
- 鬼手抄底早已是策略池第二优先级（SIGNAL_PRIORITY=92），但 label 简写成
  「抄底」，邮件/前端难以辨认；
- 12-17 的 5 只鬼手抄底票中 4 只是创业板/科创板（用户已关闭权限）、
  1 只涨停 +10%（涨停买不进）→ 全被静默过滤，用户以为「没接入」。

修复：
1) SIGNAL_LABEL['鬼手抄底'] 改为醒目「⭐鬼手抄底」；
2) _guishou_visibility_note() 汇总本轮扫描到几只、进池几只、其余未进原因
   （板块权限/涨停/翻绿/成交额/信号衰减/实时约束），写进邮件与 JSON，不静默；
3) 前端 signals.ts 的 reasons 增加鬼手抄底回测标注。

用法: backend/.venv/bin/python tests/test_regression_20261220_guishou_visible.py
"""
import sys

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
import app.tailpick as tp  # noqa: E402
from app import config  # noqa: E402
from app import tdxwatch  # noqa: E402

DAY = "2026-12-17"

print("\n[A] 标签醒目化")
check("鬼手抄底 label 醒目化", tp.SIGNAL_LABEL["鬼手抄底"] == "⭐鬼手抄底",
      str(tp.SIGNAL_LABEL["鬼手抄底"]))
check("买进A/B label 不变", tp.SIGNAL_LABEL["鬼手买进A"] == "买进A"
      and tp.SIGNAL_LABEL["鬼手买进B"] == "买进B")

print("\n[B] 可见性 note（模拟 12-17：5 只鬼手抄底信号，仅 1 只进池）")
SIG = {"date": DAY, "window": 5, "signals": {
    "300469": [{"signal": "鬼手抄底", "days_ago": 0}],   # 创业板（关闭）→ 板块权限
    "300756": [{"signal": "鬼手抄底", "days_ago": 0}],   # 创业板（关闭）
    "301377": [{"signal": "鬼手抄底", "days_ago": 0}],   # 创业板（关闭）
    "603578": [{"signal": "鬼手抄底", "days_ago": 0}],   # 涨停 +10% → 涨幅超限
    "688498": [{"signal": "鬼手抄底", "days_ago": 0}],   # 科创板（关闭）
}}
QUOTES = {
    "603578": {"change_pct": 10.0, "amount": 8e8},
    "300469": {"change_pct": -1.95, "amount": 5e8},
    "300756": {"change_pct": 8.7, "amount": 5e8},
    "301377": {"change_pct": 1.27, "amount": 5e8},
    "688498": {"change_pct": -0.86, "amount": 5e8},
}

cfg = config.AppConfig()
cfg.market_filter.cyb = False
cfg.market_filter.kcb = False
cfg.market_filter.main_board = True
picked_in = [{"code": "603578", "name": "主板票", "signal": "⭐鬼手抄底"}]

p = [patch(tdxwatch, "latest_signals", lambda *a, **k: dict(SIG)),
     patch(ds, "spot_quote_map", lambda codes: {c: QUOTES[c] for c in codes if c in QUOTES}),
     patch(ds, "effective_trading_date", lambda: {"date": DAY.replace("-", ""),
                                                   "previous_date": "2026-12-16"}),
     patch(tp, "load_config", lambda: cfg)]
try:
    note1 = tp._guishou_visibility_note(DAY, [])          # 一只都没进池
    note2 = tp._guishou_visibility_note(DAY, picked_in)   # 603578 进池
finally:
    unpatch(p)

check("扫描到 5 只", "扫描到 5 只" in note1, note1)
check("当日 5 只", "当日 5 只" in note1, note1)
check("未进池时有 5 只未进", "未进 300469" in note1 and "688498" in note1, note1)
check("创业板标为板块权限关闭", "300469(板块权限关闭)" in note1, note1)
check("科创板标为板块权限关闭", "688498(板块权限关闭)" in note1, note1)
check("进 1 只时提示已进入候选 1 只", "已进入候选 1 只" in note2, note2)
check("进池票不再列为未进", "603578(" not in note2.split("未进")[-1] if "未进" in note2 else True, note2)
check("含回测依据与降级", "87%/+5.7%" in note1 and "验证段转负" in note1, note1)

print("\n[C] 边界：无信号 / 日期不符 / 上游异常 → 空 note（不报错）")
p = [patch(tdxwatch, "latest_signals", lambda *a, **k: {"date": DAY, "signals": {}})]
try:
    check("无鬼手信号 → 空", tp._guishou_visibility_note(DAY, []) == "")
finally:
    unpatch(p)

p = [patch(tdxwatch, "latest_signals", lambda *a, **k: {"date": "2026-12-01",
                                                         "signals": {"600001": [{"signal": "鬼手抄底", "days_ago": 0}]}}),
     patch(ds, "effective_trading_date", lambda: {"date": DAY.replace("-", ""),
                                                   "previous_date": "2026-12-16"})]
try:
    check("日期不符 → 空", tp._guishou_visibility_note(DAY, []) == "")
finally:
    unpatch(p)

p = [patch(tdxwatch, "latest_signals", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))]
try:
    check("上游异常 → 空不抛", tp._guishou_visibility_note(DAY, []) == "")
finally:
    unpatch(p)

print(f"\n===== PASS={len(PASS)} FAIL={len(FAIL)} =====")
if FAIL:
    print("失败项:", FAIL)
    sys.exit(1)
print("结果: 全部通过")
