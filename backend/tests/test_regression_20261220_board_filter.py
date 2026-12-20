"""回归（2026-12-20）：尾盘三档按 market_filter 板块开关过滤（kcb/cyb/bj）。

问题：用户已在配置中关闭创业板/科创板，但 12-16 尾盘邮件仍推送
鼎泰高科(301377)——tailpick 三档只硬编码排除北交所（4/8/92 开头），
kcb/cyb 开关从未接入，导致无交易权限的票被推、用户无法操作。

修复：tailpick._board_allowed() 统一按 market_filter 判定；compose 三档
（strategy/dip/technical）统一剔除并写 board_note，不做静默过滤。

覆盖：
1) 判定口径：主板放行；cyb=False 剔除 300/301；kcb=False 剔除 688/689；
   北交所恒剔除；开关打开则放行；config 桩缺 market_filter 时缺省放行；
2) compose 三档：创业板/科创板票全部剔除，主板补足；board_note 明示；
3) 真实 config.json 当前值（kcb=False/cyb=False）落地核对。

用法: backend/.venv/bin/python tests/test_regression_20261220_board_filter.py
"""
import sys
import tempfile
from pathlib import Path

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
from app import config  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="tailpick_board_"))
DAY = "2026-12-20"


def mk_cfg(cyb, kcb, bj=False, main=True):
    c = config.AppConfig()
    c.market_filter.cyb = cyb
    c.market_filter.kcb = kcb
    c.market_filter.bj = bj
    c.market_filter.main_board = main
    return c


print("\n[A] 判定口径（真实配置默认 kcb=False / cyb=False）")
_real_cfg = tp.load_config()
print("  当前配置 main/kcb/cyb:", _real_cfg.market_filter.main_board,
      _real_cfg.market_filter.kcb, _real_cfg.market_filter.cyb)
check("主板 600xxx 放行", tp._board_allowed("600001"))
check("主板 000xxx 放行", tp._board_allowed("000700"))
check("创业板 301xxx 剔除", not tp._board_allowed("301377"))
check("创业板 300xxx 剔除", not tp._board_allowed("300750"))
check("科创板 688xxx 剔除", not tp._board_allowed("688001"))
check("北交所 830xxx 恒剔除", not tp._board_allowed("830001"))

# 开关打开 → 放行
p = [patch(tp, "load_config", lambda: mk_cfg(cyb=True, kcb=True))]
try:
    check("开关打开：创业板放行", tp._board_allowed("301377"))
    check("开关打开：科创板放行", tp._board_allowed("688001"))
finally:
    unpatch(p)

# 缺 market_filter 的极简桩 → 放行（兼容老测试）
class Stub:
    pass
p = [patch(tp, "load_config", lambda: Stub())]
try:
    check("极简config桩：主板放行", tp._board_allowed("600001"))
    check("极简config桩：创业板缺省放行", tp._board_allowed("301377"))
    check("极简config桩：北交所仍剔除", not tp._board_allowed("830001"))
finally:
    unpatch(p)

print("\n[B] compose 三档统一过滤（模拟 12-16 场景）")


def s(code, name, pool):
    return {"code": code, "name": name, "pool": pool, "price": 10.0,
            "pct": 4.0, "vr": 1.5, "amount_yi": 5.0, "band": "核心",
            "signal": "技术补位" if pool == "technical" else "买进A",
            "days_ago": 0}


STRAT = [s("301377", "鼎泰高科", "strategy"), s("002920", "德赛西威", "strategy")]
DIP = [s("688001", "科创某", "dip"), s("000815", "主板低吸", "dip")]
TECH = [s("300750", "宁德时代", "technical"), s("600126", "杭钢股份", "technical")]

def compose_patched(cfg_obj=None):
    patches = [patch(ds, "effective_trading_date", lambda: {"date": DAY}),
        patch(tp, "hot_board_codes", lambda *a, **k: set()),
        patch(tp, "yesterday_zt_streaks", lambda *a, **k: {}),
        patch(tp, "strategy_candidates", lambda *a, **k: list(STRAT)),
        patch(tp, "underwater_candidates", lambda *a, **k: list(DIP)),
        patch(tp, "technical_candidates", lambda *a, **k: list(TECH)),
        patch(ds, "fresh_quote_map", lambda codes, date=None: {
            x["code"]: {"price": x["price"], "change_pct": x["pct"],
                        "amount": x["amount_yi"] * 1e8, "turnover": 5.0,
                        "quote_time": f"{DAY.replace('-', '')}143500"} for x in STRAT + DIP + TECH
            if x["code"] in codes}),
        patch(tp, "_large_low_turnover", lambda *a, **k: False),
        patch(tp, "_sealed", lambda *a, **k: False),
        patch(market_scan, "afternoon_unaccepted_breakout", lambda *a, **k: False),
        patch(tp, "_is_weak_mao", lambda *a, **k: False),
        patch(tp, "_is_fake_breakout", lambda *a, **k: False),
        patch(tp, "_is_vp_weekly_chase", lambda *a, **k: False),
        patch(tp, "_mark_box_top", lambda *a, **k: None),
        patch(tp, "etf_advice", lambda: {"buy": [], "dip": [], "review": []}),
        patch(tp, "_trading", lambda: False)]
    if cfg_obj is not None:
        patches.append(patch(tp, "load_config", lambda: cfg_obj))
    try:
        return tp.compose("尾盘")
    finally:
        unpatch(patches)


r = compose_patched()

codes = [x["code"] for x in r["stocks"]]
print("  候选:", codes)
check("创业板 301377 被剔除", "301377" not in codes)
check("科创板 688001 被剔除", "688001" not in codes)
check("创业板 300750 被剔除", "300750" not in codes)
check("主板 002920 保留", "002920" in codes)
check("主板 000815 保留", "000815" in codes)
check("主板 600126 保留", "600126" in codes)
check("board_note 明示剔除数", "板块权限过滤" in (r.get("board_note") or "") and
      "3 只" in (r.get("board_note") or ""), r.get("board_note", "")[:120])

# 打开开关后同场景应放行
class OpenCfg(Stub):
    class scan:
        vp_weekly_avoid_enabled = False
    class market_filter:
        cyb = True
        kcb = True
        bj = False
        main_board = True


r2 = compose_patched(cfg_obj=OpenCfg())
codes2 = [x["code"] for x in r2["stocks"]]
check("开关打开：301377 恢复入选", "301377" in codes2, str(codes2))
check("开关打开：不再写 board_note", not r2.get("board_note"), str(r2.get("board_note"))[:100])

print(f"\n===== PASS={len(PASS)} FAIL={len(FAIL)} =====")
if FAIL:
    print("FAILED:", FAIL)
    sys.exit(1)
