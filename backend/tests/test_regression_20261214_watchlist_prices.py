"""标的池刷新优先使用当日有效实时价，盘中不把旧收盘价冒充最新价。"""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, main


class WatchlistPriceTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg = config.AppConfig(watchlist=["000668"])
        self.stack.enter_context(patch.object(main, "load_config", return_value=self.cfg))
        self.stack.enter_context(patch.object(main.ds, "stock_code_names", return_value={"000668": "测试"}))
        self.stack.enter_context(patch.object(main.mainwave, "scan_watchlist", return_value=[]))
        self.hist = pd.DataFrame({
            "date": ["2026-12-11"], "close": [10.0], "pct_change": [1.0],
            "volume": [100.0], "turnover": [2.0],
        })
        self.stack.enter_context(patch.object(main.ds, "stock_history", return_value=self.hist))

    def test_refresh_uses_current_quote_not_previous_close(self):
        self.stack.enter_context(patch.object(main.ds, "effective_trading_date", return_value={
            "date": "20261214", "is_closed": False, "market_status": "trading",
        }))
        self.stack.enter_context(patch.object(main.ds, "fresh_quote_map", return_value={
            "000668": {"price": 10.5, "change_pct": 5.0, "quote_time": "20261214140500"},
        }))

        row = main._watchlist_rows()["rows"][0]
        self.assertEqual((row["price"], row["change_pct"], row["date"]),
                         (10.5, 5.0, "2026-12-14"))

    def test_current_quote_is_displayed_even_when_history_is_unavailable(self):
        self.stack.enter_context(patch.object(main.ds, "effective_trading_date", return_value={
            "date": "20261214", "is_closed": False, "market_status": "trading",
        }))
        self.stack.enter_context(patch.object(main.ds, "fresh_quote_map", return_value={
            "000668": {"price": 10.5, "change_pct": 5.0, "quote_time": "20261214140500"},
        }))
        self.stack.enter_context(patch.object(main.ds, "stock_history", return_value=None))

        row = main._watchlist_rows()["rows"][0]
        self.assertEqual((row["price"], row["change_pct"]), (10.5, 5.0))

    def test_refresh_does_not_show_stale_close_as_live_price(self):
        self.stack.enter_context(patch.object(main.ds, "effective_trading_date", return_value={
            "date": "20261214", "is_closed": False, "market_status": "trading",
        }))
        self.stack.enter_context(patch.object(main.ds, "fresh_quote_map", return_value={}))

        row = main._watchlist_rows()["rows"][0]
        self.assertIsNone(row["price"])
        self.assertIsNone(row["change_pct"])

    def test_closed_market_uses_completed_close(self):
        self.stack.enter_context(patch.object(main.ds, "effective_trading_date", return_value={
            "date": "20261211", "is_closed": True, "market_status": "closed",
        }))
        fresh = self.stack.enter_context(patch.object(main.ds, "fresh_quote_map"))

        row = main._watchlist_rows()["rows"][0]
        self.assertEqual((row["price"], row["change_pct"]), (10.0, 1.0))
        fresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
