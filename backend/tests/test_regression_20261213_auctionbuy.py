"""竞价提前提醒/开盘前复核：时序、价格锚、投递重试与调度。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auctionbuy as ab, config, datasource as ds, notifier, notifications
from app import patternwatch, replay, scanstore, scheduler, tdxwatch, lanban, duanbanwatch
import pandas as pd


class Clock(datetime):
    current = datetime(2026, 12, 14, 9, 23, tzinfo=ab.SH)

    @classmethod
    def now(cls, tz=None):
        return cls.current


class AuctionBuyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = config.AppConfig()
        self.cfg.notification = [config.NotifierConfig(id="mail", enabled=True)]
        self.cfg.market_regime.ignition_enabled = False
        self.cfg.market_filter.max_price = 100
        self.cfg.holdings = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(scanstore, "DATA", Path(self.temp.name)))
        self.stack.enter_context(patch.object(ab, "datetime", Clock))
        self.stack.enter_context(patch.object(ab, "effective_config", lambda: self.cfg))
        self.site = self.stack.enter_context(patch.object(notifications, "add"))
        self.mail = self.stack.enter_context(patch.object(notifier, "broadcast", return_value=[{"success": True}]))
        Clock.current = datetime(2026, 12, 14, 9, 23, tzinfo=ab.SH)
        self.item = {"code": "600001", "name": "测试", "sources": ["反包候选"],
                     "life_line": 9., "reference_close": 10.}
        self.state = {"date": "2026-12-14", "prev_date": "2026-12-11",
                      "items": [self.item], "pool_codes": ["600001"],
                      "gate": "", "errors": [], "phases": {}}
        scanstore.save("auction_buy", self.state)
        self.quote = {"name": "测试", "price": 10., "bid_price": 10.3,
                      "pre_close": 10., "open": 10.3, "quote_time": "20261214092300"}
        self.quotes = self.stack.enter_context(patch.object(ds, "spot_quote_map", return_value={"600001": self.quote}))

    def review_clock(self):
        Clock.current = datetime(2026, 12, 14, 9, 26, tzinfo=ab.SH)
        self.quote["quote_time"] = "20261214092500"

    def test_preview_uses_bid_and_review_uses_matched_open(self):
        first = ab.check("preview")
        self.assertEqual(first["items"][0]["price"], 10.3)
        self.assertEqual(first["items"][0]["decision"], "可考虑")
        self.assertEqual(first["items"][0]["max_buy"], 10.35)
        self.review_clock()
        self.quote.update(price=12., open=10.32)
        second = ab.check("review")
        self.assertEqual(second["items"][0]["price"], 10.32)
        self.assertEqual(second["items"][0]["max_buy"], 10.35)
        self.assertIn("集合竞价已结束", self.site.call_args.args[1])
        self.assertEqual(self.site.call_count, 2)

    def test_review_rejects_gap_above_preview_cap(self):
        ab.check("preview")
        self.review_clock()
        self.quote["open"] = 10.4
        row = ab.check("review")["items"][0]
        self.assertEqual(row["decision"], "放弃")
        self.assertIn("超", row["note"])
        self.assertEqual(row["previous_decision"], "可考虑")

    def test_restart_dedup_and_failed_channel_retry(self):
        self.mail.return_value = [{"success": False}]
        self.assertFalse(ab.check("preview")["success"])
        self.mail.return_value = [{"success": True}]
        self.assertTrue(ab.check("preview")["success"])
        ab.check("preview")
        self.assertEqual(self.site.call_count, 1)
        self.assertEqual(self.mail.call_count, 2)
        self.assertEqual(len(scanstore.load("auction_buy")["phases"]["preview"]["delivered"]), 2)

    def test_old_missing_future_quote_waits_for_retry(self):
        for stamp in ("20261211092300", "", "20261214092400", "20261214092000"):
            self.quote["quote_time"] = stamp
            self.assertFalse(ab.check("preview")["success"])
        self.assertEqual(self.site.call_count, 0)
        self.assertFalse(scanstore.load("auction_buy")["phases"])
        self.quote["quote_time"] = "20261214092300"
        self.assertTrue(ab.check("preview")["success"])

    def test_no_bid_never_uses_yesterday_last_trade(self):
        self.quote.pop("bid_price")
        self.assertIsNone(ab._quote(self.quote, Clock.current, "preview"))

    def test_review_rejects_pre_match_timestamp_and_missing_open(self):
        self.review_clock()
        self.quote["quote_time"] = "20261214092459"
        self.assertFalse(ab.check("review")["success"])
        self.quote["quote_time"] = "20261214092500"
        self.quote["open"] = 0
        self.assertFalse(ab.check("review")["success"])

    def test_no_late_or_weekend_notifications(self):
        for now, phase in [(datetime(2026, 12, 14, 9, 25, tzinfo=ab.SH), "preview"),
                           (datetime(2026, 12, 14, 9, 30, tzinfo=ab.SH), "review"),
                           (datetime(2026, 12, 13, 9, 23, tzinfo=ab.SH), "preview")]:
            Clock.current = now
            self.assertFalse(ab.check(phase)["success"])
        self.quotes.assert_not_called()

    def test_quote_latency_cannot_send_after_auction_window(self):
        def delayed(codes):
            Clock.current = datetime(2026, 12, 14, 9, 25, tzinfo=ab.SH)
            return {"600001": self.quote}
        self.quotes.side_effect = delayed
        self.assertFalse(ab.check("preview")["success"])
        self.site.assert_not_called()

    def test_enabled_combined_chain_suppresses_old_duanban_email(self):
        with patch.object(scheduler, "load_config", return_value=self.cfg), \
             patch.object(duanbanwatch, "auction_check") as old:
            scheduler._duanban_auction_job()
        old.assert_not_called()

    def test_gate_and_special_sources_stay_observation(self):
        row = ab._classify(self.item, self.quote, Clock.current, "preview", "点火不足")
        self.assertEqual(row["decision"], "观察")
        for source in ("断板观察", "烂板接力"):
            self.quote["bid_price"] = 10.6
            row = ab._classify(self.item | {"sources": [source]}, self.quote, Clock.current, "preview", "")
            self.assertEqual(row["decision"], "观察")

    def test_weak_overheated_broken_lifeline_are_rejected(self):
        for price in (8.9, 9.8, 10.7, 10.99):
            self.quote["bid_price"] = price
            row = ab._classify(self.item, self.quote, Clock.current, "preview", "")
            self.assertEqual(row["decision"], "放弃")

    def test_ignition_missing_data_does_not_promote_candidate(self):
        self.cfg.market_regime.ignition_enabled = True
        self.assertEqual(ab.check("preview")["items"][0]["decision"], "观察")

    def test_price_filter_and_missing_candidate_never_expand_pool(self):
        self.cfg.market_filter.max_price = 10.
        self.assertEqual(ab.check("preview")["items"][0]["decision"], "放弃")
        self.state["items"] = []
        scanstore.save("auction_buy", self.state)
        self.assertEqual(ab.check("preview")["items"], [])

    def test_preparation_uses_friday_for_monday_and_skips_holdings(self):
        self.cfg.holdings = ["600001"]
        self.cfg.market_regime.ignition_bomb_gate_enabled = False
        self.cfg.market_regime.momentum_dead_zone_enabled = False
        self.cfg.market_regime.enabled = False
        with patch.object(ds, "previous_trading_date", return_value="20261211"), \
             patch.object(replay, "trading_dates", return_value=["2026-12-10", "2026-12-11"]), \
             patch.object(patternwatch, "war_map", return_value={"success": True, "prev_date": "2026-12-11", "candidates": [self.item]}) as war, \
             patch.object(tdxwatch, "latest_signals", return_value={"date": "2026-12-10", "signals": {}}), \
             patch.object(lanban, "candidates", return_value={"date": "2026-12-10", "candidates": []}), \
             patch.object(duanbanwatch, "latest", return_value={"date": "2026-12-10", "items": []}), \
             patch.object(ds, "limit_up_pool_detail", return_value=[]):
            ab.prepare()
        state = scanstore.load("auction_buy")
        self.assertEqual(state["items"], [])
        self.assertEqual(state["prev_date"], "2026-12-11")
        self.assertTrue(state["errors"])
        war.assert_called_once_with(top_n=0, session_date="2026-12-14")

    def test_war_map_zero_means_all_and_session_date_includes_yesterday(self):
        df = pd.DataFrame({"date": ["2026-12-10", "2026-12-11"], "close": [9., 10.], "pct_change": [-8., 2.]})
        def prepare(prev_day, **kwargs):
            patternwatch.state.rev_candidates = {"600001"}
        with patch.object(replay, "trading_dates", return_value=["2026-12-10", "2026-12-11"]), \
             patch.object(ds, "effective_trading_date", return_value={"date": "20261211"}), \
             patch.object(patternwatch, "_prepare_day", side_effect=prepare), \
             patch.object(ds, "stock_code_names", return_value={}), \
             patch.object(ds, "industry_map_full", return_value={}), \
             patch.object(patternwatch, "_prev_day_row", return_value=1), \
             patch.object(replay, "_bars", {"600001": df}), \
             patch.object(replay, "market_sentiment", return_value={}):
            result = patternwatch.war_map(0, "2026-12-14")
        self.assertEqual(result["prev_date"], "2026-12-11")
        self.assertEqual(len(result["candidates"]), 1)

    def test_migration_preserves_custom_times(self):
        old = {"scan": {"early_review_time": "09:31", "lanban_auction_time": "09:24"}}
        migrated = config._migrate(old)
        self.assertEqual(migrated["scan"]["early_review_time"], "09:26")
        self.assertEqual(migrated["scan"]["lanban_auction_time"], "09:23")
        custom = config._migrate({"scan": {"early_review_time": "09:27", "lanban_auction_time": "09:22"}})
        self.assertEqual(custom["scan"]["early_review_time"], "09:27")
        self.assertEqual(custom["scan"]["lanban_auction_time"], "09:22")

    def test_scheduler_refresh_same_jobs_and_disable_removes_all(self):
        with patch.object(scheduler, "load_config", return_value=self.cfg), \
             patch.object(scheduler, "_warm_caches"), \
             patch.object(scheduler, "_scheduler", None):
            scheduler.start()
            try:
                self.cfg.scan.lanban_auction_time = "09:23"
                self.cfg.scan.early_review_time = "09:26"
                expected = {"auction_buy_prepare": 18, "lanban_auction": 23, "early_review": 26,
                            "auction_buy_prepare_retry": 19, "lanban_auction_retry": 24, "early_review_retry": 28}
                for name, minute in expected.items():
                    job = scheduler._scheduler.get_job(name)
                    self.assertIn(f"minute='{minute}'", str(job.trigger))
                    self.assertEqual(job.misfire_grace_time, 15)
                before = {j.id for j in scheduler._scheduler.get_jobs()}
                scheduler.refresh()
                self.assertEqual(before, {j.id for j in scheduler._scheduler.get_jobs()})
                self.cfg.scan.auction_buy_enabled = False
                scheduler.refresh()
                self.assertFalse(set(expected) & {j.id for j in scheduler._scheduler.get_jobs()})
            finally:
                scheduler.stop()


if __name__ == "__main__":
    unittest.main()
