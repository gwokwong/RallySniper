"""反包快车道可买进性分级（P0~P4）回归：封板/承接/质量/环境/升级去重。

打桩到本地内存，不联网、不依赖 data/config.json 真实内容。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from app import config as conf, patternwatch as pw, replay  # noqa: E402


TODAY = "20261219"


def quote(code: str, price: float, *, op: float, low: float, high: float, pre: float = 10.0) -> dict:
    return {"code": code, "name": code, "price": price, "pre_close": pre,
            "open": op, "low": low, "high": high, "volume": 1_000_000,
            "amount": 3e8, "volume_ratio": 3.0, "quote_time": TODAY + "100000"}


def bars() -> dict[str, pd.DataFrame]:
    # 近 lookback 日有洗盘大跌（-8%），wash_close=9.0；用 10.0 作上一交易日收盘
    return {"600001": pd.DataFrame({"date": ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"],
                                     "close": [10.0, 9.0, 9.5, 10.0],
                                     "pct_change": [0.0, -8.0, 5.5, 5.2],
                                     "high": [10.2, 10.1, 10.0, 10.5],
                                     "low": [9.8, 8.8, 8.9, 9.4],
                                     "volume": [1e6] * 4})}


class TestPatternBuyability(unittest.TestCase):
    def setUp(self):
        self.cfg = conf.AppConfig()
        self.cfg.scan.pattern_watch_enabled = True
        self.cfg.scan.pattern_fast_seconds = 45
        self.cfg.notification = []
        self.state = pw.PatternState()
        self.state.reset_for(TODAY)
        self.state.prepared = True
        self.state.rev_candidates = {"600001"}
        self.state.rev_support = {"600001": 9.0}
        self.keys = []

    def run_poll(self, q: dict, *, median: float = 4.0, degraded: bool = False,
                 ignition_on: bool = True):
        """用真实 validated_quotes 过报价，捕获通知，返回本次新增警报。"""
        quotes = {q["code"]: q}
        def fake_add(title, body, rows, **kw):
            self.keys.append((title, body, rows))
        with patch.object(pw, "load_config", lambda: self.cfg), \
             patch.object(pw.ds, "market_status", lambda: {"status": "trading"}), \
             patch.object(pw.ds, "effective_trading_date",
                          lambda: {"date": TODAY, "previous_date": "20261218"}), \
             patch.object(pw.ds, "fresh_quote_map",
                          lambda codes, target: {k: {**v, "change_pct": round((v["price"] / v["pre_close"] - 1) * 100, 2)}
                                                 for k, v in quotes.items()}), \
             patch.object(pw.ds, "ignition_premium",
                          lambda d: {"median": median, "degraded": degraded}), \
             patch.object(pw.ds, "limit_price", lambda code, pre: 11.0), \
             patch.object(pw.ds, "spot_quote_map", lambda codes: quotes), \
             patch.object(pw, "state", self.state), \
             patch.object(replay, "_bars", bars()), \
             patch.object(pw, "_prev_day_row", lambda code, prev: 2), \
             patch.object(pw.notifications, "add", fake_add), \
             patch.object(pw.notifier, "broadcast", lambda *a, **k: None):
            # 打桩 tdx/lanban/hsb 来源为空，只留 rev 候选
            with patch("app.tdxwatch.latest_signals", lambda n: {"signals": {}}), \
                 patch("app.lanban.candidates", lambda: {"candidates": []}), \
                 patch.object(replay, "trading_dates", lambda: ["2026-12-18", "2026-12-19"]), \
                 patch.object(replay, "lu_codes_on", lambda d: set()):
                r = pw.poll_fast()
        return r

    def test_actionable_when_unsealed_absorb_and_detach_ge_3(self):
        # 开10、低9.7、收10.5：破开盘后收回，脱离开盘+5%，未封板，点火期 → 可买窗口
        q = quote("600001", 10.5, op=10.0, low=9.7, high=10.6)
        r = self.run_poll(q)
        rev = [x for x in r["new"] if x.get("absorb") is not None]
        self.assertEqual(len(rev), 1)
        self.assertTrue(rev[0]["actionable"])
        self.assertFalse(rev[0]["sealed"])
        self.assertIn("可买窗口", rev[0]["pattern"])
        self.assertIn("现价可小仓挂单", rev[0]["detail"])
        self.assertTrue(self.keys)
        self.assertNotIn("尾盘推送", self.keys[-1][1])  # P0：删掉自我否定的尾盘确认句

    def test_sealed_downgraded_to_observation(self):
        # 收在涨停价 11.0 = limit → 难买桶，必须降级
        q = quote("600001", 11.0, op=10.5, low=10.2, high=11.0)
        r = self.run_poll(q)
        rev = r["new"][0]
        self.assertTrue(rev["sealed"])
        self.assertFalse(rev["actionable"])
        self.assertIn("仅观察", rev["pattern"])
        self.assertIn("买不到", rev["detail"])

    def test_weak_detach_downgraded(self):
        # 开10.5、收10.55（涨幅+5.5%满足异动门槛）：脱离开盘仅+0.5% <1% → 弱承接，不可买
        q = quote("600001", 10.55, op=10.5, low=10.3, high=10.9)
        r = self.run_poll(q)
        rev = r["new"][0]
        self.assertFalse(rev["actionable"])
        self.assertIn("<1%", rev["detail"])

    def test_no_absorb_downgraded(self):
        # 低点未破开盘：无强承接，只观察（涨幅够 near_board）
        q = quote("600001", 10.5, op=10.0, low=10.1, high=10.6)
        r = self.run_poll(q)
        rev = r["new"][0]
        self.assertFalse(rev["absorb"])
        self.assertFalse(rev["actionable"])
        self.assertIn("未出现破开盘后收回", rev["detail"])

    def test_ebbing_regime_downgrades_core_buy_point(self):
        # 形态完全达标，但点火读数 1.0 < 阈值 3.0 → 退潮期降级为观察
        q = quote("600001", 10.5, op=10.0, low=9.7, high=10.6)
        r = self.run_poll(q, median=1.0)
        rev = r["new"][0]
        self.assertTrue(rev["absorb"])
        self.assertFalse(rev["actionable"])
        self.assertIn("退潮期", rev["detail"])
        self.assertIn("点火读数", self.keys[-1][1])

    def test_degraded_ignition_fails_open_but_is_note(self):
        # 点火读数缺失 → 放行（不静默），但正文标注
        q = quote("600001", 10.5, op=10.0, low=9.7, high=10.6)
        r = self.run_poll(q, degraded=True, median=None)
        self.assertTrue(r["new"][0]["actionable"])
        self.assertIn("缺失", self.keys[-1][1])

    def test_upgrade_from_watch_to_actionable_gets_second_push(self):
        # P2：先推"进行中"（脱离不足），后转强成"可买窗口"→ 应再推一次
        weak = quote("600001", 10.55, op=10.5, low=10.3, high=10.9)
        first = self.run_poll(weak)
        self.assertFalse(first["new"][0]["actionable"])
        self.assertEqual(len(self.keys), 1)
        strong = quote("600001", 10.5, op=10.0, low=9.7, high=10.6)
        second = self.run_poll(strong)
        self.assertTrue(second["new"][0]["actionable"])
        self.assertEqual(len(self.keys), 2)  # 升级再推一次
        # 已推可买窗口后，同档重复不再推
        third = self.run_poll(strong)
        self.assertEqual(third["new"], [])
        self.assertEqual(len(self.keys), 2)

    def test_frontend_row_carries_actionable_flag(self):
        q = quote("600001", 10.5, op=10.0, low=9.7, high=10.6)
        self.run_poll(q)
        row = self.keys[-1][2][0]
        self.assertTrue(row["actionable"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
