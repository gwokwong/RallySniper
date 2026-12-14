"""持仓行情按交易日和时段校验，不启动调度或外部请求。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, main


class ScreenHoldingsTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg = config.AppConfig(holdings=['000001', '000002'], holding_costs={'000001': 10, '000002': 9})
        self.stack.enter_context(patch.object(main, 'load_config', return_value=self.cfg))
        self.eff = {'date': '20261214', 'market_status': 'trading'}
        self.stack.enter_context(patch.object(main.ds, 'effective_trading_date', return_value=self.eff))
        self.stack.enter_context(patch.object(main.ds, 'stock_code_names', return_value={}))
        self.clock = self.stack.enter_context(patch.object(main.ds, 'datetime', wraps=datetime))
        self.clock.now.return_value = datetime(2026, 12, 14, 14, 5, 30)
        self.quote = {'price': 11, 'pre_close': 10, 'change_pct': 1.2, 'quote_time': '20261214140500'}
        self.raw = {'000001': self.quote, '000002': dict(self.quote, quote_time='20261211150000')}
        self.spot = self.stack.enter_context(patch.object(main.ds, 'spot_quote_map', return_value=self.raw))

    def rows(self):
        return main.holdings_detail()['data']['rows']

    def test_live_quotes_are_repriced_and_invalid_rows_remain_without_prices(self):
        for stamp in ['20261211150000', '20261214140359', '20261214140600', None]:
            self.raw['000002']['quote_time'] = stamp
            live, stale = self.rows()
            self.assertEqual((live['quote_status'], live['quote_time'], live['price'], live['change_pct'],
                              live['profit_pct']), ('live', '20261214140500', 11, 10, 10))
            self.assertEqual((stale['code'], stale['quote_status']), ('000002', 'stale'))
            for field in ['price', 'change_pct', 'quote_time', 'profit_pct']:
                self.assertIsNone(stale[field])
        self.raw.clear()
        self.assertEqual([r['quote_status'] for r in self.rows()], ['stale', 'stale'])

    def test_lunch_and_close_are_not_live(self):
        for status, hour, stamp, label in [('lunch', 12, '20261214113000', 'lunch'),
                                           ('after_hours', 16, '20261214150000', 'close'),
                                           ('pre_open', 8, '20261211150000', 'close')]:
            self.clock.now.return_value = datetime(2026, 12, 14, hour)
            self.eff.update(market_status=status, date=stamp[:8])
            self.quote['quote_time'] = stamp
            row = self.rows()[0]
            self.assertEqual((row['quote_status'], row['change_pct']), (label, 10))

    def test_close_rejects_invalid_price_bad_time_and_future_stamp(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 16)
        self.eff['market_status'] = 'after_hours'
        for stamp, price in [('150000', 0), ('145959', 11), ('250000', 11), ('160001', 11)]:
            self.quote.update(price=price, quote_time='20261214' + stamp)
            row = self.rows()[0]
            self.assertEqual((row['quote_status'], row['price']), ('stale', None))

    def test_empty_list_skips_quote_fetch(self):
        self.cfg.holdings = []
        self.assertEqual(self.rows(), [])
        self.spot.assert_not_called()


if __name__ == '__main__':
    unittest.main()
