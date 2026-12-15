"""形态慢车道与次日低吸：交易日、报价、过期及投递链路回归。"""
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, notifications, notifier, patternwatch as pw
from app import replay, tailpick as tp


class Clock(datetime):
    current = datetime(2026, 12, 14, 10, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.current.replace(tzinfo=tz) if tz else cls.current


class WatchChains(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.cfg = config.AppConfig()
        self.cfg.notification = [config.NotifierConfig(id="one", enabled=True)]
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for obj, key, value in (
            (tp, "WATCH_FILE", self.path / "watch.json"), (tp, "datetime", Clock),
            (ds, "datetime", Clock), (pw, "datetime", Clock), (tp, "load_config", lambda: self.cfg),
            (pw, "load_config", lambda: self.cfg), (pw, "state", pw.PatternState()),
            (ds, "effective_trading_date", lambda: {"date": Clock.current.strftime("%Y%m%d"), "market_status": "trading"}),
            (ds, "market_status", lambda: {"status": "trading"}),
            (ds, "previous_trading_date", lambda: "20261211"),
            (ds, "industry_boards", lambda: None), (ds, "industry_map_full", lambda: {}),
        ):
            self.stack.enter_context(patch.object(obj, key, value))
        Clock.current = datetime(2026, 12, 14, 10, 0)
        self.site = self.stack.enter_context(patch.object(notifications, "add"))
        self.email = self.stack.enter_context(patch.object(notifier, "broadcast", return_value=[{"success": True}]))
        self.quote = {"name": "测试", "price": 11.1, "low": 11., "quote_time": "20261214100000"}
        self.spot = self.stack.enter_context(patch.object(ds, "spot_quote_map", return_value={"600001": self.quote}))
        self.stock = {"code": "600001", "name": "测试", "pool": "strategy"}
        self.frame = pd.DataFrame({"date": ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
                                   "close": [10., 10., 10., 10., 10., 11.], "low": [9.8] * 5 + [10.5]})

    def watch(self, created="20261211"):
        state = {"created": created, "items": [{"code": "600001", "name": "测试", "zone_lo": 11., "zone_hi": 11.33, "stop": 10.5}]}
        tp._save_watch(state)
        return state

    def pattern(self):
        pw.state.date = "20261214"
        pw.state.prepared = True
        pw.state.high_base = {"600001": 10.}
        pw.state.industry_map = {"600001": "芯片"}
        self.quote.update(pre_close=10., change_pct=11., volume_ratio=2., high=11.1)

    def test_signal_close_anchors_buy_zone(self):
        with patch.object(ds, "effective_trading_date", return_value={"date": "20261211"}), \
             patch.object(ds, "stock_history", return_value=self.frame):
            item = tp.build_buy_watch([self.stock])[0]
        self.assertEqual((item["zone_lo"], item["zone_hi"], item["stop"]), (11., 11.33, 10.5))

    def test_history_must_include_signal_date_and_not_future_row(self):
        with patch.object(ds, "effective_trading_date", return_value={"date": "20261211"}), \
             patch.object(ds, "stock_history", return_value=self.frame.iloc[:-1]):
            self.assertEqual(tp.build_buy_watch([self.stock]), [])
        future = pd.concat([self.frame, pd.DataFrame([{"date": "2026-12-14", "close": 20., "low": 19.}])], ignore_index=True)
        with patch.object(ds, "effective_trading_date", return_value={"date": "20261211"}), \
             patch.object(ds, "stock_history", return_value=future):
            self.assertEqual(tp.build_buy_watch([self.stock])[0]["zone_lo"], 11.)

    def test_expired_watch_does_not_reactivate(self):
        self.watch("20261210")
        self.assertEqual(tp.watch_check()["alerts"], [])
        self.spot.assert_not_called()

    def test_friday_watch_valid_on_monday_and_restart_dedups(self):
        self.watch()
        self.assertEqual(len(tp.watch_check()["alerts"]), 1)
        self.assertEqual(tp.watch_check()["alerts"], [])
        self.assertEqual(self.site.call_count, 1)
        self.assertEqual(self.email.call_count, 1)
        self.assertTrue(json.loads(tp.WATCH_FILE.read_text())["items"][0].get("events"))

    def test_failed_email_only_retries_failed_channel(self):
        self.watch()
        self.email.side_effect = [[{"success": False}], [{"success": True}]]
        tp.watch_check()
        tp.watch_check()
        self.assertEqual(self.site.call_count, 1)
        self.assertEqual(self.email.call_count, 2)

    def test_no_email_channel_still_creates_site_notification(self):
        self.cfg.notification = []
        self.watch()
        tp.watch_check()
        self.site.assert_called_once()

    def test_broken_watch_never_becomes_buy_again(self):
        self.watch()
        self.quote.update(price=10.4, low=10.4)
        self.assertIn("破位", tp.watch_check()["alerts"][0]["kind"])
        self.quote.update(price=11.1, low=10.4)
        self.assertEqual(tp.watch_check()["alerts"], [])
        self.assertTrue(tp._load_watch()["items"][0]["invalid"])

    def test_intraday_low_below_stop_invalidates_even_after_rebound(self):
        self.watch()
        self.quote["low"] = 10.4
        alerts = tp.watch_check()["alerts"]
        self.assertTrue(alerts)
        self.assertIn("破位", alerts[0]["kind"])

    def test_old_missing_future_quotes_never_alert(self):
        for stamp in ("20261211100000", "", "20261214100100", "20261214095500"):
            self.watch()
            self.quote["quote_time"] = stamp
            self.assertEqual(tp.watch_check()["alerts"], [])
        self.site.assert_not_called()

    def test_off_switch_stops_direct_checks(self):
        self.watch()
        self.cfg.scan.tailpick_watch_enabled = False
        self.assertEqual(tp.watch_check()["alerts"], [])
        self.spot.assert_not_called()

    def test_same_day_rebuild_preserves_invalid_and_delivery(self):
        self.watch()
        self.quote.update(price=10.4, low=10.4)
        tp.watch_check()
        with patch.object(ds, "effective_trading_date", return_value={"date": "20261211"}), \
             patch.object(ds, "stock_history", return_value=self.frame):
            tp.persist_buy_watch([self.stock])
        self.assertTrue(tp._load_watch()["items"][0]["invalid"])

    def test_pattern_fetches_explicit_codes_and_produces_signal(self):
        self.pattern()
        result = pw.poll()
        self.assertEqual(self.spot.call_args.args[0], ["600001"])
        self.assertTrue(result["new"])

    def test_empty_pattern_quotes_preserve_fast_lane_dedup(self):
        self.pattern()
        pw.state.alerted = {"600001:rev"}
        self.spot.return_value = {}
        pw.poll()
        self.assertEqual(pw.state.alerted, {"600001:rev"})

    def test_pattern_preparation_ignores_today_in_calendar(self):
        with patch.object(replay, "trading_dates", return_value=["2026-12-11", "2026-12-14"]), \
             patch.object(pw, "_prepare_day") as prepare:
            pw.poll()
        prepare.assert_called_once_with("2026-12-11")

    def test_pattern_failed_site_does_not_consume_dedup(self):
        self.pattern()
        self.site.side_effect = RuntimeError("失败")
        with self.assertRaises(RuntimeError):
            pw.poll()
        self.assertNotIn("600001:brk", pw.state.alerted)
        self.site.side_effect = None
        self.assertTrue(pw.poll()["new"])

    def test_midpoint_filters_history_and_live_low_for_pattern_watch(self):
        self.pattern()
        df = self.frame.assign(high=11., low=10., volume=[100, 100, 400, 300, 200, 100],
                               pct_change=[0., 0., 10., -8., 0., 0.])
        df.loc[2, ['close', 'low']] = [11., 9.]
        with patch.object(replay, '_load_bars', return_value={'600001': df}), \
             patch.object(replay, '_dlists', {'600001': list(df.date)}), \
             patch.object(replay, '_bars', {'600001': df}):
            df.loc[3, 'low'] = 9.99
            pw._prepare_day('2026-12-11')
            self.assertFalse(pw.state.wzt_base)
            self.assertFalse(pw.state.rev_candidates)
            df.loc[3, 'low'] = 10.
            pw._prepare_day('2026-12-11')
            self.assertEqual(pw.state.wzt_base['600001']['support'], 10.)
            self.quote['low'] = 9.99
            pw.poll()
            self.assertFalse({'600001:rev', '600001:wzt'} & pw.state.alerted)
            self.quote['low'] = 10.
            pw.poll()
            self.assertTrue({'600001:rev', '600001:wzt'} <= pw.state.alerted)

    def test_pattern_daily_cap_applies_to_multiple_hits_on_same_stock(self):
        self.pattern()
        self.cfg.scan.pattern_max_alerts = 1
        pw.state.wzt_base = {"600001": {"ph": 10., "support": 9., "ldate": "2026-12-11"}}
        result = pw.poll()
        self.assertEqual(len(result["new"]), 1)
        self.assertEqual(pw.state.day_alerts, 1)

    def test_board_switch_disables_detection_and_fetch(self):
        self.pattern()
        self.cfg.scan.pattern_board_alert = False
        with patch.object(ds, "industry_boards", return_value=pd.DataFrame({"板块名称": ["测试"], "涨跌幅": [8.]})) as board:
            result = pw.poll()
        board.assert_not_called()
        self.assertFalse(any(x["code"] == "--" for x in result["new"]))

    def test_new_signal_day_allows_same_stock_again(self):
        self.watch()
        tp.watch_check()
        Clock.current = datetime(2026, 12, 15, 10, 0)
        self.quote["quote_time"] = "20261215100000"
        self.watch("20261214")
        with patch.object(ds, "previous_trading_date", return_value="20261214"):
            self.assertEqual(len(tp.watch_check()["alerts"]), 1)


if __name__ == "__main__":
    unittest.main()
