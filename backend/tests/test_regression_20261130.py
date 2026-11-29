"""2026-11-30 回归套件：买入端胜率三条过滤（换手率 / 情绪广度 / 洗盘反包位置）。

覆盖：
1) 三个新配置字段的默认值与边界（turnover_max=8、ignition_min_breadth=60、位置过滤默认关）
2) 换手率上限在 _scan_one 里生效（>8% 不出信号，≤8% 放行，缺失换手率时降级放行）
3) 洗盘反包位置过滤：低位反包放行 / 高位反包（近10日涨超5% 或 贴近60日高）被剔除
4) 位置过滤关闭时恢复原行为（默认不干扰既有信号）

用法: backend/.venv/bin/python tests/test_regression_20261130.py
说明: 不联网、不写真实 config.json，可安全重复运行。
"""
import sys
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import numpy as np
import pandas as pd

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name} {detail}")


from app import config as C
from app import mainwave as mw
from app import market_scan as ms

# ===== 1) 配置默认值 =====
mf = C.MarketFilterConfig()
check("配置·换手率上限默认 8%", mf.turnover_max == 8.0, str(mf.turnover_max))
check("配置·换手率上限可设 0 关闭", C.MarketFilterConfig(turnover_max=0).turnover_max == 0.0)
mr = C.MarketRegimeConfig()
check("配置·情绪广度默认 60 家", mr.ignition_min_breadth == 60, str(mr.ignition_min_breadth))
sr = C.StrategyRules()
check("配置·位置过滤默认关", sr.wash_pos_filter_enabled is False)
check("配置·位置阈值 近10日≤5% / 距60日高≤-10%",
      sr.wash_gain10_max == 5.0 and sr.wash_dist60h_max == -10.0,
      f"{sr.wash_gain10_max}/{sr.wash_dist60h_max}")
# 旧配置（无这些字段）能正常迁移，不会因缺字段报错
old = C._migrate({"notification": [{"type": "email"}], "strategy_rules": {"pullback_vol_ratio": 2.0}})
cfg_old = C.AppConfig.model_validate(old)
check("配置·旧配置补齐新字段", cfg_old.market_filter.turnover_max == 8.0
      and cfg_old.market_regime.ignition_min_breadth == 60)


# ===== 2) 换手率上限在 _scan_one 生效 =====
def _hist(n=60, base=10.0):
    idx = pd.date_range("2026-06-01", periods=n, freq="B")
    close = np.full(n, base, dtype=float)
    return pd.DataFrame({
        "date": idx.strftime("%Y-%m-%d"), "open": close, "close": close,
        "high": close, "low": close, "volume": np.full(n, 1e6),
        "amount": np.full(n, 1e8), "turnover": np.full(n, 5.0),
        "pct_change": np.zeros(n),
    })


_orig_hist, _orig_enrich, _orig_wash = ms.ds.stock_history, ms.ds.enrich_market_metrics, mw._strategy_wash_reversal
try:
    ms.ds.stock_history = lambda code, days=130: _hist()
    # 直接给"洗盘反包必中"，只测换手率闸门本身
    mw._strategy_wash_reversal = lambda d, r: {"hit": True, "stage": "trigger",
                                               "reasons": ["测试反包"], "strength": 7.0}
    enabled = {"涨停回调": False, "强势续攻": False, "洗盘反包": True}
    rules = C.StrategyRules().model_dump()

    def run(turnover):
        ms.ds.enrich_market_metrics = lambda code, hist, flows=None, names=None: {
            "name": "测试", "volume_ratio": 2.0, "turnover": turnover,
            "net_inflow": 0, "inflow": 0, "outflow": 0}
        return ms._scan_one("600001", "测试", rules, {}, {}, enabled,
                            {"turnover_max": 8.0, "vp_combo_filter_enabled": False})

    check("换手·12% > 8% 不出信号", len(run(12.0)) == 0)
    check("换手·8.5% 略超上限被剔除", len(run(8.5)) == 0)
    check("换手·7.9% 放行", len(run(7.9)) == 1)
    check("换手·上限 0 时不限（12% 放行）",
          len(ms._scan_one("600001", "测试", rules, {}, {}, enabled,
                           {"turnover_max": 0, "vp_combo_filter_enabled": False})) == 1)
    check("换手·缺失换手率时降级放行", len(run(None)) == 1)
finally:
    ms.ds.stock_history, ms.ds.enrich_market_metrics, mw._strategy_wash_reversal = \
        _orig_hist, _orig_enrich, _orig_wash


# ===== 3) 洗盘反包位置过滤 =====
def _wash_hist(prefix_closes, wash_pct=-8.0, final_pct=10.0):
    """构造：prefix 收盘序列 → 洗盘日 → 反包涨停日。返回带 pct_change 的原始K线。"""
    closes = list(prefix_closes)
    wash_prev = closes[-1]
    wash_close = wash_prev * (1 + wash_pct / 100)
    closes.append(wash_close)
    closes.extend([wash_close] * 2)          # 洗盘后两日横盘
    final_close = closes[-1] * (1 + final_pct / 100)
    closes.append(final_close)
    n = len(closes)
    close = np.array(closes, dtype=float)
    pct = np.zeros(n)
    pct[1:] = (close[1:] / close[:-1] - 1) * 100
    high = close * 1.002
    high[-1] = close[-1]                     # 封板：收盘=最高
    idx = pd.date_range("2026-06-01", periods=n, freq="B")
    return pd.DataFrame({
        "date": idx.strftime("%Y-%m-%d"), "open": close * 0.995, "close": close,
        "high": high, "low": close * 0.99, "volume": np.full(n, 1e6),
        "amount": np.full(n, 1e8), "turnover": np.full(n, 5.0), "pct_change": pct,
    })


# 低位：前高 20 元长期回落至 12，洗盘 -8% 后反包 —— 距60日高远、近10日涨幅小 → 放行
low_prefix = [20.0] * 40 + [15.0, 14.0, 13.5, 13.0, 12.6, 12.2, 12.0, 12.0, 12.0, 12.0]
d_low = mw._indicators(_wash_hist(low_prefix), "600001", "测试")
# 高位：一路上涨 12→14，洗盘 -8% 后反包 —— 近10日涨幅>5%、贴近60日高 → 剔除
high_prefix = [12.0] * 50 + [12.4, 12.8, 13.2, 13.5, 13.8, 14.0, 14.2, 14.3, 14.4, 14.5]

r_on = C.StrategyRules(wash_pos_filter_enabled=True).model_dump()
r_off = C.StrategyRules(wash_pos_filter_enabled=False).model_dump()

hit_low_off = mw._strategy_wash_reversal(d_low, r_off).get("hit", False)
hit_low_on = mw._strategy_wash_reversal(d_low, r_on).get("hit", False)
check("位置·低位反包在过滤关闭时命中（构造有效）", hit_low_off is True)
check("位置·低位反包开启过滤后仍放行", hit_low_on is True)

d_high = mw._indicators(_wash_hist(high_prefix), "600002", "测试")
close_h = float(d_high["close"].iloc[-1])
g10_h = (close_h / float(d_high["close"].iloc[-11]) - 1) * 100
check("位置·高位样本近10日涨幅确实 > 5%", g10_h > 5.0, f"{g10_h:.2f}%")
check("位置·高位反包过滤关闭时命中（构造有效）",
      mw._strategy_wash_reversal(d_high, r_off).get("hit", False) is True)
check("位置·高位反包开启过滤后被剔除",
      mw._strategy_wash_reversal(d_high, r_on).get("hit", False) is False)

# 阈值松紧：两个阈值都放到最宽，高位样本应放行（验证拦截确实来自这两条）
r_loose = C.StrategyRules(wash_pos_filter_enabled=True, wash_gain10_max=50.0,
                          wash_dist60h_max=0.0).model_dump()
check("位置·两阈值放宽到最宽后高位样本放行",
      mw._strategy_wash_reversal(d_high, r_loose).get("hit", False) is True)

# 距60日高单独生效：把 gain10 放宽到 20% 但距离要求收紧到 -3%（高位贴近新高 → 剔除）
r_dist = C.StrategyRules(wash_pos_filter_enabled=True, wash_gain10_max=20.0,
                         wash_dist60h_max=-3.0).model_dump()
check("位置·距60日高门槛收紧后高位样本被剔除",
      mw._strategy_wash_reversal(d_high, r_dist).get("hit", False) is False)


print(f"\n===== 通过 {len(PASS)} / {len(PASS) + len(FAIL)} =====")
for f in FAIL:
    print("  待修:", f)
sys.exit(1 if FAIL else 0)
