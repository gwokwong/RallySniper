"""当天持仓卖出提醒与尾盘买入精选不可同时推荐同一只股票。"""
from contextlib import ExitStack
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, sellwatch, tailpick, tdxwatch


class TailpickSellConflictTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(ds, "effective_trading_date", return_value={"date": "20261214"}))
        self.stack.enter_context(patch.object(tailpick, "load_config", return_value=config.AppConfig()))
        self.stack.enter_context(patch.object(sellwatch, "latest", return_value=[
            {"code": "600171", "date": "2026-12-14", "strategy": "尾盘拉涨停", "exit_alert": True},
            {"code": "600519", "date": "2026-12-11", "strategy": "旧提醒", "exit_alert": True},
        ]))

    def test_compose_excludes_same_day_sell_alert_from_both_candidate_pools(self):
        strategies = self.stack.enter_context(patch.object(tailpick, "strategy_candidates", return_value=[
            {"code": "600171", "name": "上海贝岭"},
            {"code": "000001", "name": "平安银行"},
        ]))
        technical = self.stack.enter_context(patch.object(tailpick, "technical_candidates", return_value=[]))
        self.stack.enter_context(patch.object(tailpick, "hot_board_codes", return_value=set()))
        self.stack.enter_context(patch.object(tailpick, "yesterday_zt_streaks", return_value={}))
        self.stack.enter_context(patch.object(tailpick, "etf_advice", return_value={"buy": [], "dip": [], "review": []}))
        self.stack.enter_context(patch.object(tailpick, "_trading", return_value=False))

        result = tailpick.compose("尾盘")

        self.assertEqual([s["code"] for s in result["stocks"]], ["000001"])
        self.assertEqual(strategies.call_count, 1)
        self.assertEqual(result['label'], '尾盘')
        self.assertIn("600171", technical.call_args.kwargs["exclude"])

    def test_broken_limit_cannot_reenter_through_technical_pool(self):
        quotes = {c: dict(price=10.4, pre_close=10, change_pct=4, high=high, amount=8e8,
                          quote_time='20261214144000') for c, high in
                  [('600001', 11), ('600002', 10.5), ('600003', 11), ('600004', 10.5)]}
        quotes['600005'] = {**quotes['600004'], 'amount': 20e8, 'turnover': 1.01}
        hits = {c: [{'signal': '鬼手买进A'}] for c in ['600001', '600002']}
        for obj, name, value in [
            (tdxwatch, 'latest_signals', {'date': '20261214', 'signals': hits}),
            (tailpick, 'hot_board_codes', set()), (tailpick, 'yesterday_zt_streaks', {}),
            (tailpick, 'technical_candidates', [{'code': '600003'}, {'code': '600004'}, {'code': '600005'}]),
            (tailpick, 'etf_advice', {'buy': [], 'dip': [], 'review': []}),
            (tailpick, '_trading', False), (ds, 'fresh_quote_map', quotes),
        ]:
            self.stack.enter_context(patch.object(obj, name, return_value=value))
        self.assertEqual([s['code'] for s in tailpick.compose('尾盘')['stocks']], ['600002', '600004'])

    def test_technical_pool_skips_large_low_turnover_even_without_cap_field(self):
        df = pd.DataFrame({'代码': ['600150', '601668', '600003', '600004'], '名称': ['甲','乙','丙','丁'],
                           '最新价': [36.87, 4.84, 10., 12.], '涨跌幅': [3.10, 3.20, 4., 4.],
                           '成交额': [30.4e8, 20.03e8, 5e8, 30e8], '换手率': [1.10, 1.01, 1., 2.5]})
        with patch.object(ds, 'stock_spot', return_value=df):
            rows = tailpick.technical_candidates(set(), hot=set(), yzt={})
        self.assertEqual({row['code'] for row in rows}, {'600003', '600004'})

    def test_latest_hides_saved_stock_after_same_day_sell_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stack.enter_context(patch.object(tailpick, "STATE_DIR", root))
            (root / "tailpick_2026-12-14.json").write_text(json.dumps({
                "date": "2026-12-14", "stocks": [
                    {"code": "600171", "name": "上海贝岭"},
                    {"code": "000001", "name": "平安银行"},
                ],
            }), encoding="utf-8")

            result = tailpick.latest()

        self.assertEqual([s["code"] for s in result["stocks"]], ["000001"])


if __name__ == "__main__":
    unittest.main()
