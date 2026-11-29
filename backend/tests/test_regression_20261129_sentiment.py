"""回归测试 2026-11-29：情绪周期引擎（sentimentwatch）。

契约：离线（合成K线 + 打桩 momentum/ignition/market_sentiment），不写真实 data/。
运行：backend/.venv/bin/python tests/test_regression_20261129_sentiment.py
"""
import sys
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import numpy as np
import pandas as pd

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name} {detail}")

try:
    import app.sentimentwatch as sw
    from app import replay as rp, datasource as ds
    import app.config as C
    from app.config import AppConfig

    # 合成市场：60根K线，末日为"今日"（40跌/10涨的普跌结构可选）
    n = 60
    dates = pd.date_range("2026-01-01", periods=n).strftime("%Y-%m-%d")
    def mk(code, closes, pct_override=None):
        closes = np.asarray(closes, dtype=float)
        vols = np.full(n, 1e5)
        p = np.concatenate([[0.0], np.diff(closes) / closes[:-1] * 100])
        return pd.DataFrame({"date": dates, "open": closes, "close": closes,
                             "high": closes * 1.01, "low": closes * 0.99,
                             "volume": vols, "pct_change": p})

    # 基础场景K线：末日温和上涨（两只涨停+多数微跌 → AD<1 分歧结构可控）
    stocks = {}
    for k in range(40):
        closes = np.linspace(10, 10.6, n) * (1 + 0.002 * np.sin(np.arange(n) / 2 + k))
        stocks[f"6000{k:02d}"] = mk(f"6000{k:02d}", closes)
    # 末日两根大阳（触发有限涨停）
    up_closes = np.linspace(10, 11.2, n)
    stocks["600099"] = mk("600099", up_closes)

    ORIG = (sw.replay, sw.ds)
    sw.replay._load_bars = lambda: stocks
    sw.replay.market_momentum = lambda days=5: {"2026-03-01": 1.0}
    sw.replay.market_sentiment = lambda: {"2026-03-01": {"bomb_rate": 20.0, "max_streak": 3}}
    sw.ds.ignition_premium = lambda *a, **k: {"median": 3.5, "prev_date": "2026-02-28", "n": 20}
    sw.ds.effective_trading_date = lambda *a, **k: {"date": "20260301", "is_closed": False}

    def panel_with(mom=None, prem=None, bomb=None, streak=None):
        if mom is not None:
            sw.replay.market_momentum = lambda days=5: {"2026-03-01": mom}
        if prem is not None:
            sw.ds.ignition_premium = lambda *a, **k: {"median": prem, "prev_date": "", "n": 20}
        if bomb is not None or streak is not None:
            sw.replay.market_sentiment = lambda: {"2026-03-01": {"bomb_rate": bomb if bomb is not None else 20,
                                                                 "max_streak": streak if streak is not None else 3}}
        return sw.build_panel("2026-03-01")

    print("[1] 六态分类")
    p = panel_with(mom=-6.0)
    check("mom5≤-5 → 冰点期", p["state"] == "冰点期" and p["coef"] == 0.25, f"{p['state']}×{p['coef']}")
    p = panel_with(mom=1.0, prem=-1.0)
    check("溢价<0 → 退潮期", p["state"] == "退潮期" and p["coef"] == 0.25, f"{p['state']}×{p['coef']}")
    p = panel_with(mom=1.0, prem=0.5, bomb=50.0)
    check("炸板率>45 → 退潮期", p["state"] == "退潮期", f"{p['state']}")
    # 分歧：末日 38 只普跌 + 1 只微涨 → AD<1
    stocks_d = {}
    for k in range(39):
        closes = np.linspace(10, 10.6, n)
        closes[-1] = closes[-2] * 0.95   # 末日 -5%
        stocks_d[f"6000{k:02d}"] = mk(f"6000{k:02d}", closes)
    up = np.linspace(10, 10.6, n); up[-1] = up[-2] * 1.01
    stocks_d["600099"] = mk("600099", up)
    sw.replay._load_bars = lambda: stocks_d
    p = panel_with(mom=1.0, prem=3.5, bomb=10.0)
    check("AD<1 普跌结构 → 分歧期", p["state"] == "分歧期" and p["coef"] == 0.5,
          f"{p['state']}×{p['coef']} ad={p['factors']['ad']}")
    # 高潮：310 只全部末日涨停（nzt≥300 触发）；一字板形态（high=close）保证封板判定成立
    stocks_h = {}
    for k in range(310):
        closes = np.linspace(10, 10.5, n)
        closes[-1] = closes[-2] * 1.099
        fr = mk(f"{600000 + k}", closes)
        fr.loc[fr.index[-1], "high"] = closes[-1]  # 收盘=最高 → 封板
        stocks_h[f"{600000 + k}"] = fr
    sw.replay._load_bars = lambda: stocks_h
    sw.replay.market_sentiment = lambda: {"2026-03-01": {"bomb_rate": 15.0, "max_streak": 7}}
    p = panel_with(mom=1.0, prem=5.5, streak=7)
    check("涨停爆发+加速度 → 高潮期", p["state"] == "高潮期" and p["coef"] == 1.0,
          f"{p['state']}×{p['coef']} nzt={p['factors']['n_zt']}")

    print("[2] 因子读数完整性")
    p = panel_with(mom=1.0, prem=3.5, bomb=10.0)
    need = {"premium", "n_zt", "accel", "max_streak", "bomb_rate", "ld", "ad", "first_ratio", "vol_chg", "mom5"}
    check("因子字段齐全", need <= set(p["factors"].keys()), f"缺{need - set(p['factors'].keys())}")
    check("决策理由非空", len(p["reasons"]) >= 1)

finally:
    pass

print(f"\n===== 通过 {len(PASS)} / {len(PASS) + len(FAIL)} =====")
sys.exit(1 if FAIL else 0)
