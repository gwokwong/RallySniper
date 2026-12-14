"""回归套件（2026-12-01 四）：尾盘优选龙头优先排序。

用户诉求：优先推龙头股，不要杂毛。回测依据（bt_tailpick_leader.py，
5 年 42852 样本，T+1 开盘）：
- 昨日连板分歧 -0.65%/25.7%、首板分歧 -0.21%/28.3%（对照 -0.09%/33.7%）→ 分歧日降权；
- 无涨停基因 & ≥10亿 胜率 37.3%、≥5亿 36.3%、当日强 5-9.5% 36.9% → 人气加分；
- 弱杂毛（<5亿 & <2%）胜率 31% 全场最差 → 硬滤。

覆盖：
A. 特征函数
 1) _scaled_pct：20cm 板折半、主板原样
 2) _is_weak_mao：弱杂毛判定（含 20cm 缩放口径）
 3) leader_bonus：成交额档/强势/热门题材加分、昨日分歧降权
B. 策略池排序
 4) 龙头（大额+强势+热门题材）优先于普通，普通优先于连板分歧
 5) 弱杂毛（小额+弱涨幅）直接硬滤不入选
C. 技术补位池
 6) 同样硬滤弱杂毛
 7) 热门题材大额股排前
D. compose 复用
 8) hot/yzt 只算一次，两池共享
E. push 邮件
 9) 龙头标签（热门题材/分歧）出现在正文

用法: backend/.venv/bin/python tests/test_regression_20261201_leader.py
"""
import json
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
import app.tailpick as tp  # noqa: E402
import app.tdxwatch as tdxwatch  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="leader_"))
cfgmod.CONFIG_FILE = TMP / "config.json"
cfgmod._config = None

# ----------------------------- A. 特征函数 -----------------------------
print("\n[A] 特征函数")

check("scaled: 20cm 折半", tp._scaled_pct("301001", 12.0) == 6.0)
check("scaled: 688 折半", tp._scaled_pct("688001", 8.0) == 4.0)
check("scaled: 主板原样", tp._scaled_pct("600001", 6.0) == 6.0)
check("weak_mao: 小额弱涨幅", tp._is_weak_mao("600001", 1.5, 3.0) is True)
check("weak_mao: 涨幅达标保留", tp._is_weak_mao("600001", 2.5, 3.0) is False)
check("weak_mao: 大额保留", tp._is_weak_mao("600001", 1.5, 6.0) is False)
check("weak_mao: 20cm 缩放口径", tp._is_weak_mao("301001", 3.0, 3.0) is True)

check("bonus: ≥10亿", tp.leader_bonus("600001", 5.0, 12.0, set(), {}) == 9.0)   # 6+3
check("bonus: ≥5亿", tp.leader_bonus("600001", 5.0, 8.0, set(), {}) == 6.0)     # 3+3
check("bonus: 小额惩罚", tp.leader_bonus("600001", 1.5, 3.0, set(), {}) == -10.0)  # -6-4（弱）
check("bonus: 热门题材", tp.leader_bonus("600001", 5.0, 12.0, {"600001"}, {}) == 15.0)
check("bonus: 昨日连板分歧重罚", tp.leader_bonus("600001", 5.0, 8.0, set(), {"600001": 3}) == -6.0)
check("bonus: 昨日首板分歧轻罚", tp.leader_bonus("600001", 5.0, 8.0, set(), {"600001": 1}) == 1.0)

# ----------------------------- B. 策略池排序 -----------------------------
print("\n[B] 策略池排序")

TDX = {"date": "2026-11-30", "signals": {
    "600001": [{"signal": "鬼手买进A", "days_ago": 0}],  # 龙头：12亿+6.5%+热门题材
    "600002": [{"signal": "鬼手买进A", "days_ago": 0}],  # 普通：8亿+4%
    "600003": [{"signal": "鬼手买进A", "days_ago": 0}],  # 连板分歧：8亿+4%+昨日3板
    "600004": [{"signal": "鬼手买进A", "days_ago": 0}],  # 弱杂毛：3亿+1%
}}


def q(code, price, pct, amount, name="X"):
    return {"quote_time": "20261130150000", "code": code, "name": name, "price": price, "change_pct": pct,
            "amount": amount, "high": price * 1.01,
            "volume_ratio": 1.5, "turnover": 5.0, "pre_close": price / (1 + pct / 100)}


QUOTES = {
    "600001": q("600001", 10.0, 6.5, 12e8, "龙头甲"),
    "600002": q("600002", 8.0, 4.0, 8e8, "普通乙"),
    "600003": q("600003", 8.0, 4.0, 8e8, "分歧丙"),
    "600004": q("600004", 5.0, 1.0, 3e8, "杂毛丁"),
}
p = [patch(ds, "effective_trading_date", lambda: {"date": "20261130"}),
     patch(tdxwatch, "latest_signals", lambda *a, **k: dict(TDX)),
     patch(ds, "spot_quote_map", lambda codes: {c: QUOTES[c] for c in codes if c in QUOTES}),
     patch(tp, "hot_board_codes", lambda *a, **k: {"600001"}),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {"600003": 3})]
try:
    strat = tp.strategy_candidates(hot={"600001"}, yzt={"600003": 3})
finally:
    unpatch(p)
codes = [x["code"] for x in strat]
check("龙头优先（大额+强势+题材）", codes[:1] == ["600001"], str(codes))
check("连板分歧沉底", codes[-1] == ["600003"][-1] and "600003" in codes, str(codes))
check("弱杂毛硬滤", "600004" not in codes, str(codes))
check("排序 龙头>普通>分歧", codes.index("600001") < codes.index("600002") < codes.index("600003"),
      str(codes))
lead0 = strat[0]
check("龙头字段回传", lead0.get("hot_board") is True and lead0.get("leader", 0) > 0,
      json.dumps(lead0, ensure_ascii=False)[:150])

# ----------------------------- C. 技术补位池 -----------------------------
print("\n[C] 技术补位池")

SPOT = pd.DataFrame({
    "代码": ["sz301003", "sh600102", "sh600103"],
    "名称": ["杂毛一", "普通二", "题材三"],
    "最新价": [10.0, 10.0, 10.0],
    "涨跌幅": [3.2, 4.0, 4.5],     # 20cm 板 3.2% → 缩放 1.6 <2 且 3亿 → 弱杂毛
    "成交额": [3e8, 8e8, 12e8],
    "换手率": [5.0, 5.0, 6.0],
    "量比": [1.5, 1.8, 2.0],
    "最高": [10.2, 10.2, 10.2],
})
p = [patch(ds, "stock_spot", lambda *a, **k: SPOT),
     patch(tp, "hot_board_codes", lambda *a, **k: {"600103"}),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {})]
try:
    tech = tp.technical_candidates(exclude=set(), hot={"600103"}, yzt={})
finally:
    unpatch(p)
tcodes = [x["code"] for x in tech]
check("补位池硬滤弱杂毛（20cm 缩放口径）", "301003" not in tcodes, str(tcodes))
check("补位池保留普通", "600102" in tcodes, str(tcodes))
check("题材大额排前", tcodes[:1] == ["600103"], str(tcodes))

# ----------------------------- D. compose 复用 -----------------------------
print("\n[D] compose 复用")

cnt = {"hot": 0, "yzt": 0}


def cnt_hot(*a, **k):
    cnt["hot"] += 1
    return set()


def cnt_yzt(*a, **k):
    cnt["yzt"] += 1
    return {}


p = [patch(tp, "hot_board_codes", cnt_hot),
     patch(tp, "yesterday_zt_streaks", cnt_yzt),
     patch(tdxwatch, "latest_signals", lambda *a, **k: {"signals": {}}),
     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame()),
     patch(ds, "effective_trading_date", lambda *a, **k: {"date": "20261130"}),
     patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_etf_pre", lambda *a, **k: {"buy": [], "sell": [], "near": []}),
     patch(tp, "_trading", lambda *a, **k: True)]
try:
    tp.compose("尾盘")
finally:
    unpatch(p)
check("hot/yzt 各只算一次（两池共享）", cnt["hot"] == 1 and cnt["yzt"] == 1,
      f"hot={cnt['hot']} yzt={cnt['yzt']}")

# ----------------------------- E. push 邮件标签 -----------------------------
print("\n[E] push 邮件标签")

pushed = []
fake_cfg = type("C", (), {})()
fake_cfg.notification = None
tp.STATE_DIR = TMP / "state"
tp.STATE_DIR.mkdir(parents=True, exist_ok=True)
TODAY = "2026-11-30"
p = [patch(tp, "hot_board_codes", lambda *a, **k: {"600001"}),
     patch(tp, "yesterday_zt_streaks", lambda *a, **k: {"600003": 3}),
     patch(tdxwatch, "latest_signals", lambda *a, **k: dict(TDX)),
     patch(ds, "spot_quote_map", lambda codes: {c: QUOTES[c] for c in codes if c in QUOTES}),
     patch(ds, "stock_spot", lambda *a, **k: pd.DataFrame()),
     patch(ds, "effective_trading_date", lambda *a, **k: {"date": TODAY}),
     patch(tp, "etf_advice", lambda *a, **k: {"buy": [], "dip": [], "review": []}),
     patch(tp, "_etf_pre", lambda *a, **k: {"buy": [], "sell": [], "near": []}),
     patch(tp, "_trading", lambda *a, **k: False),
     patch(tp, "load_config", lambda: fake_cfg),
     patch(tp.notifications, "add", lambda *a, **k: pushed.append((a[0], a[1])))]
try:
    rr = tp.push("尾盘")
finally:
    unpatch(p)
check("push 成功且杂毛未入选", rr.get("success") is True
      and "600004" not in json.dumps(rr.get("stocks") or []), str(rr)[:150])
title, body = pushed[0]
check("热门题材标签", "·热门题材" in body)
check("连板分歧标签", "昨日3连板分歧" in body, body[:300])

print(f"\n{'=' * 46}")
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败用例：")
    for x in FAIL:
        print("  -", x)
    sys.exit(1)
