"""封单薄弱提醒（sellwatch._seal_weak_alert）：涨停封住但封单资金不足 → 风险提示。

回测依据：bt_sealmoney.py（1359 事件）——收盘口径弱封单组多为大盘股、次日并不差
（市值效应主导，幸存者偏差），盘中「首封封单小→炸板」无法历史回测；本提醒定位为
盘中风险提示工具（预警级、非卖出纪律），阈值：封单<2000万 或 封单/流通市值<0.5%。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from app import config, datasource as ds, sellwatch as sw


class SealWeakTest(unittest.TestCase):
    def setUp(self):
        self.q = {"code": "600160", "name": "巨化股份", "price": 27.05,
                  "pre_close": 24.59, "open": 24.8, "high": 27.05, "low": 24.7,
                  "change_pct": 10.0, "volume_ratio": 3.0,
                  "quote_time": "20261216103000"}
        self.pool = [{"code": "600160", "seal_fund": 15_000_000, "float_mv": 2_000_000_000}]
        self.p_price = patch.object(ds, "limit_price", return_value=27.05)
        self.p_pool = patch.object(ds, "limit_up_pool_detail", return_value=self.pool)
        self.m_price = self.p_price.start()
        self.m_pool = self.p_pool.start()
        self.addCleanup(self.p_price.stop)
        self.addCleanup(self.p_pool.stop)

    def alert(self):
        return sw._seal_weak_alert("600160", "巨化股份", self.q, "2026-12-16")

    def test_weak_seal_triggers_warning(self):
        """封单1500万(0.075%流通市值) → 预警。"""
        a = self.alert()
        self.assertIsNotNone(a)
        self.assertEqual(a["strategy"], "封单薄弱")
        self.assertEqual(a["level"], "预警")
        self.assertIn("炸板概率高", "".join(a["reasons"]))
        self.assertIn("非卖出纪律", "".join(a["reasons"]))

    def test_strong_seal_no_alert(self):
        """封单3亿(1.5%) → 不触发。"""
        self.pool[0].update(seal_fund=300_000_000)
        self.assertIsNone(self.alert())

    def test_big_cap_thin_ratio_triggers(self):
        """大盘股封单2亿但流通800亿(0.25%) → 触发（封单比口径）。"""
        self.pool[0].update(seal_fund=200_000_000, float_mv=80_000_000_000)
        a = self.alert()
        self.assertIsNotNone(a)
        self.assertIn("0.25%流通市值", a["reasons"][0])

    def test_mid_seal_only_ratio_weak_triggers(self):
        """封单1900万、流通50亿(0.38%)：绝对值<2000万+比率<0.5% 双条件命中。"""
        self.pool[0].update(seal_fund=19_000_000, float_mv=5_000_000_000)
        a = self.alert()
        self.assertIsNotNone(a)
        self.assertIn("<2000万", a["reasons"][1])

    def test_not_sealed_no_alert(self):
        """未封住（现价低于涨停价）→ 不在此通道。"""
        self.q["price"] = 26.5
        self.assertIsNone(self.alert())

    def test_pool_missing_no_alert(self):
        """实时池未收录（接口延迟）→ 不提醒。"""
        self.pool.clear()
        self.assertIsNone(self.alert())

    def test_pool_data_error_no_alert(self):
        """池接口异常 → 静默不提醒。"""
        with patch.object(ds, "limit_up_pool_detail", side_effect=RuntimeError("x")):
            self.assertIsNone(self.alert())

    def test_seal_fund_zero_no_alert(self):
        """封单资金缺失（0）→ 不提醒。"""
        self.pool[0]["seal_fund"] = 0
        self.assertIsNone(self.alert())


if __name__ == "__main__":
    unittest.main()
