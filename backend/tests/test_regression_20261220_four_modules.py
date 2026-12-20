"""四模块优化回归（2026-12-20）。

- 水下低吸地量过滤见 test_regression_20261216_dipwatch.py（新增 2 用例）。
- 本文件覆盖：鬼手抄底/减仓信号附带成交额档位（scan_day），
  scheduler 对大市值鬼手抄底的降级提示，
  以及「地量倍量」形态信号（严格窗口口径）的触发/反例/scan_day 集成，
  与其审计回退（前视偏差证实无优势 → 不得作为买点推送）。
"""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, notifications, notifier, replay, scheduler, signalstore, tdxwatch


def make_df(n=140, amt_yi=0.5):
    """构造含深跌+放量大涨的K线，使鬼手抄底在末行触发。volume 为股数。"""
    rng = np.random.default_rng(7)
    close = 10 + np.cumsum(rng.normal(0, 0.15, n))
    # 造深跌：中段连续阴跌，末日放量大涨8%+
    close[100:135] = np.linspace(close[99], close[99] * 0.6, 35)
    close[-1] = close[-2] * 1.10
    vol = np.full(n, 1e7, dtype=float)
    vol[-1] = 3e7
    # 反推 volume 使 volume*close/1e8 ≈ amt_yi
    vol[-1] = amt_yi * 1e8 / close[-1]
    dates = pd.date_range("2026-06-01", periods=n, freq="B").strftime("%Y-%m-%d").tolist()
    dates[-1] = "2026-12-18"
    return pd.DataFrame({
        "date": dates,
        "open": close * 0.99, "close": close, "high": close * 1.02,
        "low": close * 0.97, "volume": vol, "pct_change": np.r_[0, np.diff(close) / close[:-1] * 100],
    })


def make_dlbl_df(n=90):
    """构造「低位涨停→缩量洗盘→地量→倍量阳」序列。

    前70行自12线性跌到7（涨停日 c=7.7 < MA60≈9.5，低位成立）。
    z=70 涨停放量5e6；z+1..z+8 缩量至1.2e5（窗口[z+3,z+32]最低=d=z+7）；
    z+9 量3e5=2×前日 但为阴线（不触发）；z+10 量6e5 阳线 → 触发地量倍量。
    """
    c = np.empty(n); o = np.empty(n); v = np.empty(n)
    c[:70] = np.linspace(12.0, 7.0, 70)
    o[:70] = c[:70] * 1.001
    v[:70] = 1e6
    z = 70
    c[z] = c[z - 1] * 1.10; o[z] = c[z] * 0.995; v[z] = 5e6
    for k in range(z + 1, z + 9):
        c[k] = c[k - 1] * 0.99; o[k] = c[k] * 1.001
    v[z + 1:z + 9] = [4e5, 3e5, 2.5e5, 2e5, 1.5e5, 1.3e5, 1.2e5, 1.5e5]
    # z+9: 倍量但阴线 → 不触发
    c[z + 9] = c[z + 8] * 0.99; o[z + 9] = c[z + 9] * 1.001; v[z + 9] = 3e5
    # z+10: 倍量阳 → 触发
    c[z + 10] = c[z + 9] * 1.05; o[z + 10] = c[z + 10] * 0.99; v[z + 10] = 6e5
    for k in range(z + 11, n):
        c[k] = c[k - 1] * 0.99; o[k] = c[k] * 1.001; v[k] = 3e5
    dates = pd.date_range("2026-08-01", periods=n, freq="B").strftime("%Y-%m-%d").tolist()
    return pd.DataFrame({
        "date": dates, "open": o, "close": c,
        "high": np.maximum(c, o) * 1.01, "low": np.minimum(c, o) * 0.99,
        "volume": v,
        "pct_change": np.r_[0, np.diff(c) / c[:-1] * 100],
    })


class FourModules(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(notification=[])
        self.patch(config, '_config', self.cfg)

    def _scan_with_tier(self, code, amt_yi):
        """打桩信号恒触发，只验证 scan_day 的成交额档位附加逻辑。"""
        df = make_df(amt_yi=amt_yi)
        n = len(df)
        sig = {"鬼手抄底": np.zeros(n, bool)}
        sig["鬼手抄底"][-1] = True
        self.patch(replay, 'trading_dates', return_value=["2026-12-18"])
        self.patch(replay, '_load_bars', return_value={code: df})
        self.patch(ds, 'stock_code_names', return_value={code: "测试票"})
        self.patch(tdxwatch, '_compute_signals', return_value=sig)
        return tdxwatch.scan_day("2026-12-18")

    def test_scan_day_attaches_amount_tier_large(self):
        out = self._scan_with_tier("600111", 15.0)
        guishou = [x for x in out if x["signal"] == "鬼手抄底"]
        self.assertEqual(len(guishou), 1)
        x = guishou[0]
        self.assertIn("amt_yi", x)
        self.assertEqual(x["amt_tier"], "大")
        self.assertGreaterEqual(x["amt_yi"], 10.0)

    def test_amount_tier_small(self):
        out = self._scan_with_tier("600222", 0.8)
        guishou = [x for x in out if x["signal"] == "鬼手抄底"]
        self.assertEqual(len(guishou), 1)
        self.assertEqual(guishou[0]["amt_tier"], "小")
        self.assertLess(guishou[0]["amt_yi"], 2.0)

    # ---- 地量倍量 ----

    def test_diliang_beiliang_triggers(self):
        df = make_dlbl_df()
        out = tdxwatch._diliang_beiliang(df, "600111")
        self.assertEqual(int(out.sum()), 1, f"应恰好触发1次，实际{int(out.sum())}")
        self.assertTrue(out[80])  # z+10 倍量阳日

    def test_diliang_beiliang_needs_double_volume(self):
        df = make_dlbl_df()
        df2 = df.copy()
        df2.loc[80, "volume"] = df2.loc[80, "volume"] * 1.9 / 2.0  # 不足倍量
        self.assertEqual(int(tdxwatch._diliang_beiliang(df2, "600111").sum()), 0)

    def test_diliang_beiliang_needs_low_position(self):
        df = make_dlbl_df()
        df2 = df.copy()
        # 前70行改为上升（涨停日 c≥MA60，非低位）
        c = df["close"].to_numpy(float).copy()
        c[:70] = np.linspace(1.0, 7.0, 70)
        df2["close"] = c
        self.assertEqual(int(tdxwatch._diliang_beiliang(df2, "600111").sum()), 0)

    def test_diliang_beiliang_needs_ground_volume(self):
        df = make_dlbl_df()
        df2 = df.copy()
        # 地量不足：把洗盘窗口量抬高到 ≥ 前高量/3（5e6/3≈1.67e6）
        v = df["volume"].to_numpy(float).copy()
        v[73:80] = 2e6
        df2["volume"] = v
        self.assertEqual(int(tdxwatch._diliang_beiliang(df2, "600111").sum()), 0)

    def test_scan_day_emits_diliang(self):
        df = make_dlbl_df()
        dates = df["date"].tolist()
        self.patch(replay, 'trading_dates', return_value=[dates[80]])
        self.patch(replay, '_load_bars', return_value={"600333": df})
        self.patch(ds, 'stock_code_names', return_value={"600333": "波段测试"})
        out = tdxwatch.scan_day(dates[80])
        hits = [x for x in out if x["signal"] == "地量倍量"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["code"], "600333")
        self.assertIn("amt_tier", hits[0])

    def test_tdx_job_diliang_not_pushed_as_buy(self):
        """审计回退验证：地量倍量（前视偏差证实无优势）不得作为买点信号推送。"""
        item = {"code": "600333", "name": "波段测试", "signal": "地量倍量",
                "price": 7.4, "pct": 5.0, "amt_yi": 1.2, "amt_tier": "小"}
        added = {}
        self.patch(ds, 'market_status', return_value={"status": "open"})
        self.patch(tdxwatch, 'scan_today', return_value={"items": [item], "date": "2026-12-18"})
        self.patch(signalstore, 'record_batch', lambda rows, **k: None)
        self.patch(notifications, 'add', lambda title, body, rows=None, **k: added.update(title=title, body=body))
        self.patch(notifier, 'broadcast', lambda *a, **k: None)
        scheduler._tdx_job()
        body = added.get("body", "")
        self.assertNotIn("地量倍量·波段买点", body)
        self.assertNotIn("持有约5日", body)
        title = added.get("title", "")
        self.assertNotIn("地量倍量", title)


if __name__ == '__main__':
    unittest.main()

