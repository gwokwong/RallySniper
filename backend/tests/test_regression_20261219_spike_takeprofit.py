"""主动止盈回归：个股持仓冲高兑现 + 候选票冲高勿追（2026-12-19）。

覆盖：
1) 冲高兑现区触发（现价较昨收≥spike_zone_pct）
2) 峰值回撤兑现触发（峰值≥min 且自高点回落≥dd）
3) 两条互斥（峰值回撤优先）
4) 峰值按日重置、日内只升不降
5) 未达阈值不触发 / 数据缺失降级 / 总开关关闭
6) 浮盈文案（有成本）/ 无成本不炸
7) 候选票 watch_check 冲高出区提示 + stop 优先级最高
8) 破位通道不受影响（spike 是纯增量）

打桩到临时目录、不联网。独立脚本（非 pytest）。
"""
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


from app import config, datasource as ds, sellwatch as sw, tailpick as tp  # noqa: E402

RULES = dict(spike_enabled=True, spike_trail_enabled=True, spike_trail_min=5.0,
             spike_trail_dd=2.0, spike_zone_enabled=True, spike_zone_pct=6.0)


def mkq(price, high=None, pre=10.0, stamp="20261219100000", vr=1.2):
    return dict(name="测试", pre_close=pre, price=price,
                high=high if high is not None else price, change_pct=round((price / pre - 1) * 100, 2),
                volume_ratio=vr, quote_time=stamp)


def run_spike(code, seq, rules=None, cost=None, today="20261219"):
    """按报价序列依次调用 _spike_alerts，返回最后一轮信号 + 全部累计。"""
    sw.state.spike_peak.clear()
    allsig = []
    for q in seq:
        allsig.append(sw._spike_alerts(code, "测试", q, rules or RULES, cost, today))
    return allsig


print("== 1) 主动止盈通道（持仓票）==")
# 冲高兑现区：现价+7% → 触发
sigs = run_spike("600001", [mkq(10.7)])
check("冲高兑现区触发", len(sigs[0]) == 1 and sigs[0][0]["strategy"] == "冲高兑现区", str(sigs[0]))
check("兑现区含昨收锚点与浮盈提示语", "较昨收" in sigs[0][0]["reasons"][0])

# 未达阈值：+5% 低于6% → 不触发
sigs = run_spike("600002", [mkq(10.5)])
check("现价+5%未达6%不触发", len(sigs[0]) == 0, str(sigs[0]))

# 峰值回撤兑现：先冲到+8%高点，再回落到+5.5%（回撤2.5%）→ 峰值回撤兑现
sigs = run_spike("600003", [mkq(10.6, high=10.8), mkq(10.55, high=10.55)])
first, second = sigs[0][0]["strategy"], sigs[1][0]["strategy"]
check("冲高日先触发兑现区", first == "冲高兑现区", first)
check("回撤日升级为峰值回撤兑现", second == "冲高回落·兑现", second)
check("峰值保留当日高点10.8", abs(sigs[1][0]["peak"] - 10.8) < 1e-6, str(sigs[1][0]["peak"]))
check("回撤幅度计算正确", abs(sigs[1][0]["drawdown"] - (10.8 - 10.55) / 10.8 * 100) < 0.1, str(sigs[1][0]["drawdown"]))

# 两条互斥：同一轮既有峰值回撤又现价达标 → 只回一条（峰值回撤优先）
sw.state.spike_peak.clear()
q = mkq(10.7, high=10.9)  # 现价+7%达标，高点+9%回落1.8%<2% → 不满足回撤
one = sw._spike_alerts("600004", "测试", q, RULES, None, "20261219")
check("现价达标但回撤不足→兑现区一条", len(one) == 1 and one[0]["strategy"] == "冲高兑现区", str(one))
sw.state.spike_peak["600004"] = ("20261219", 10.9)
q2 = mkq(10.6, high=10.6)  # 回撤2.75%≥2% 且 峰值+9%≥5% → 峰值回撤兑现
two = sw._spike_alerts("600004", "测试", q2, RULES, None, "20261219")
check("回撤达标→峰值回撤兑现一条（互斥）", len(two) == 1 and two[0]["strategy"] == "冲高回落·兑现", str(two))

# 峰值日内只升不降
sw.state.spike_peak.clear()
sw._spike_alerts("600005", "测试", mkq(10.5, high=10.8), RULES, None, "20261219")
sw._spike_alerts("600005", "测试", mkq(10.4, high=10.4), RULES, None, "20261219")
check("日内峰值只升不降(仍10.8)", abs(sw.state.spike_peak["600005"][1] - 10.8) < 1e-6, str(sw.state.spike_peak))

# 跨日重置
sw._spike_alerts("600005", "测试", mkq(11.0, high=11.0, stamp="20261222093000"), RULES, None, "20261222")
check("跨日峰值重置(新日11.0)", abs(sw.state.spike_peak["600005"][1] - 11.0) < 1e-6, str(sw.state.spike_peak))

# 数据缺失降级
check("缺昨收不触发", len(sw._spike_alerts("600006", "测试", dict(mkq(10.7), pre_close=None), RULES, None, "20261219")) == 0)
check("缺现价不触发", len(sw._spike_alerts("600007", "测试", dict(mkq(10.7), price=None), RULES, None, "20261219")) == 0)

# 总开关关闭
off = dict(RULES, spike_enabled=False)
check("总开关关闭不触发", len(sw._spike_alerts("600008", "测试", mkq(10.7), off, None, "20261219")) == 0)

# 触板回落仍红盘 → 让路给「触板回落观察」，主动止盈不触发（涨停保护，避免吓出局）
with patch.object(ds, "limit_price", return_value=11.0):
    tp_q = mkq(10.8, high=11.0)  # high=涨停价，现价+8%仍红盘
    check("触板回落仍红盘→止盈让路", len(sw._spike_alerts("600011", "测试", tp_q, RULES, None, "20261219")) == 0)
    # 翻绿后不再受保护：峰值+10%、自高点回落10% → 冲高回落·兑现触发
    tn_q = mkq(9.9, high=11.0)
    sig = sw._spike_alerts("600012", "测试", tn_q, RULES, None, "20261219")
    check("触板后翻绿→兑现通道恢复", len(sig) == 1 and sig[0]["strategy"] == "冲高回落·兑现", str(sig))

# 浮盈文案
sigs = run_spike("600009", [mkq(10.7)], cost=10.0)
check("有成本7%收益", len(sigs[0]) == 1 and any("浮盈+7.0%" in r for r in sigs[0][0]["reasons"]), str(sigs[0][0]["reasons"] if sigs[0] else ""))

# 破位通道不受影响：主动止盈函数独立，不写 confirm_peak / sent_keys
before = (dict(sw.state.confirm_peak), set(sw.state.sent_keys))
sw._spike_alerts("600010", "测试", mkq(10.7), RULES, None, "20261219")
check("主动止盈不污染破位去重状态", sw.state.confirm_peak == before[0] and sw.state.sent_keys == before[1])


print("== 2) 候选票冲高勿追（watch_check）==")
# 构造独立状态，打桩 load_config / 行情 / 日期 / 持久化
with ExitStack() as st:
    tmp = Path(tempfile.mkdtemp())
    wf = tmp / "watch.json"
    cfg = config.AppConfig(holdings=[], notification=[config.NotifierConfig(enabled=True)])
    st.enter_context(patch.object(config, "_config", cfg))
    st.enter_context(patch.object(tp, "WATCH_FILE", wf))
    st.enter_context(patch.object(tp.ds, "effective_trading_date", return_value={
        "date": "20261219", "market_status": "trading", "session_date": "20261219"}))
    st.enter_context(patch.object(tp.ds, "previous_trading_date", return_value="20261218"))
    # 冻结"当前时间"到交易时段内的 10:00，否则真实系统时间（盘后）会被时段校验跳过
    fake_now = datetime(2026, 12, 19, 10, 0, 0)
    clock = st.enter_context(patch.object(tp, "datetime", wraps=datetime))
    clock.now.return_value = fake_now
    qtime = "20261219100000"
    st.enter_context(patch.object(tp.ds, "spot_quote_map", return_value={
        "601234": dict(name="候选票", price=10.8, quote_time=qtime)}))
    notice = st.enter_context(patch.object(tp.notifications, "add"))
    mail = st.enter_context(patch.object(tp.notifier, "broadcast", return_value=[{"success": True}]))

    state = {"created": "20261218", "items": [{
        "code": "601234", "name": "候选票", "zone_lo": 10.0, "zone_hi": 10.3,
        "stop": 9.5, "signal": "洗盘反包", "sig_day": "20261218"}]}
    wf.write_text(__import__("json").dumps(state, ensure_ascii=False), encoding="utf-8")

    r = tp.watch_check()
    kinds = [a["kind"] for a in r.get("alerts", [])]
    check("候选票冲出低吸区→冲高勿追提示", any("冲高" in k for k in kinds), str(kinds))
    check("冲高提示带不追高文案", any("负期望" in str(a.get("note", "")) for a in r.get("alerts", [])))
    check("冲高提示已推送", mail.call_count >= 1 and notice.call_count >= 1)

    # 二次调用不刷屏（事件已记录）
    n1 = mail.call_count
    tp.watch_check()
    check("候选票冲高提示不重复刷屏", mail.call_count == n1, f"{n1}->{mail.call_count}")

    # stop 破位优先级最高：现价跌破止损，冲高提示不应覆盖 stop
    st2 = {"created": "20261218", "items": [{
        "code": "601234", "name": "候选票", "zone_lo": 10.0, "zone_hi": 10.3,
        "stop": 9.5, "signal": "洗盘反包", "sig_day": "20261218"}]}
    wf.write_text(__import__("json").dumps(st2, ensure_ascii=False), encoding="utf-8")
    with patch.object(tp.ds, "spot_quote_map", return_value={
            "601234": dict(name="候选票", price=9.3, quote_time=qtime)}):
        r = tp.watch_check()
    kinds = [a["kind"] for a in r.get("alerts", [])]
    check("破位票仍走破位放弃（不被冲高覆盖）", any("破位" in k for k in kinds) and not any("冲高" in k for k in kinds), str(kinds))

print(f"\n==== TOTAL PASS={PASS} FAIL={FAIL} ====")
sys.exit(0 if FAIL == 0 else 1)
