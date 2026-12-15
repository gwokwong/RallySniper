"""休市日自动推送回归。调度器暂停，所有发送入口均打桩。"""
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auctionbuy, config, datasource as ds, duanbanwatch, monitor, scheduler, tailpick


class MailScheduleTest(unittest.TestCase):
    def setUp(self):
        self.cfg = config.AppConfig()
        self.cfg.notification = []
        self.cfg.scan.auction_buy_enabled = False
        self.cfg.scan.enabled = True
        self.cfg.scan.only_trading_days = False
        self.cfg.scan.only_trading_hours = False
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(config, "_config", self.cfg))
        stack.enter_context(patch.object(scheduler, "_scheduler", None))
        stack.enter_context(patch.object(scheduler, "_warm_caches"))
        self.rotate = stack.enter_context(patch.object(scheduler, "_rotate_local_log"))
        stack.enter_context(patch.object(monitor, "_scheduler", None))
        self.clock = stack.enter_context(patch.object(ds, "datetime"))
        self.check = stack.enter_context(patch.object(scheduler, "run_daily_check"))
        self.pick = stack.enter_context(patch.object(tailpick, "push", return_value={}))
        self.auction = stack.enter_context(patch.object(duanbanwatch, "auction_check", return_value={}))
        self.scan = stack.enter_context(patch.object(monitor, "scan_once"))
        start = scheduler.BackgroundScheduler.start
        stack.enter_context(patch.object(scheduler.BackgroundScheduler, "start", lambda s: start(s, paused=True)))
        scheduler.start()
        self.addCleanup(scheduler.stop)

    def run_jobs(self, instant):
        self.clock.now.side_effect = lambda tz=None: instant.astimezone(tz)
        for name in ("daily_check", "tailpick", "tailpick_plan", "duanban_auction"):
            job = scheduler._scheduler.get_job(name)
            job.func(*job.args)
        monitor._job()
        return [mock.call_count for mock in (self.check, self.pick, self.auction, self.scan)]

    def test_closed_days_before_and_after_refresh(self):
        for day in ("2026-12-12", "2026-12-13", "2026-10-01"):
            with self.subTest(day=day):
                self.assertEqual(self.run_jobs(datetime.fromisoformat(day + "T09:20:00+08:00")), [0] * 4)
            scheduler.refresh()
        self.assertEqual(self.rotate.call_count, 3)

    def test_sell_minute_job_after_start_and_refresh(self):
        self.clock.strptime.side_effect = datetime.strptime
        with patch.object(scheduler, 'run_sell_alert') as alert:
            for _ in range(2):
                job = scheduler._scheduler.get_job('sell_intraday')
                instant = datetime.fromisoformat('2026-12-15T10:00:02+08:00')
                self.assertEqual(job.trigger.get_next_fire_time(None, instant).strftime('%H:%M'), '10:01')
                limit = scheduler._scheduler.get_job('sell_limit')
                self.assertEqual(limit.trigger.get_next_fire_time(None, instant).strftime('%H:%M'), '14:45')
                self.assertEqual(tuple(limit.args), ('limit',))
                for day in ('2026-12-13', '2026-10-01', '2026-12-15'):
                    self.clock.now.return_value = datetime.fromisoformat(day + 'T10:01:00+08:00')
                    job.func(*job.args, **job.kwargs)
                alert.assert_called_once_with('intraday', price_only=True)
                alert.reset_mock()
                scheduler.refresh()

    def test_manual_push_still_available(self):
        self.clock.now.return_value = datetime(2026, 12, 13, 10)
        self.cfg.notification = [config.NotifierConfig(enabled=True)]
        result = {"success": True, "signals": [{"code": "600001", "stage": "watch"}]}
        with patch.object(scheduler.market_scan, "scan_market", return_value=result), \
             patch.object(scheduler.market_scan, "persist_last_scan"), \
             patch.object(scheduler.signalstore, "record_batch"), \
             patch.object(scheduler.notifications, "add_market_signals", return_value=None), \
             patch.object(scheduler.notifier, "broadcast", return_value=[{"success": True}]) as send:
            pushed = scheduler.run_market_push("10:00", source="手动推送")
            send.assert_called_once()
            self.assertEqual(pushed["pushed_channels"], 1)

    def test_auction_retries_after_refresh(self):
        self.cfg.scan.auction_buy_enabled = True
        scheduler.refresh()
        with patch.object(auctionbuy, "check") as check:
            for day, expected in (("2026-10-01", 0), ("2026-12-14", 4)):
                self.clock.now.return_value = datetime.fromisoformat(day + "T09:23:00+08:00")
                for name in ("lanban_auction", "lanban_auction_retry", "early_review", "early_review_retry"):
                    scheduler._scheduler.get_job(name).func()
                self.assertEqual(check.call_count, expected)

    def test_weekend_skips_calendar_and_interval_jobs(self):
        self.clock.now.return_value = datetime(2026, 12, 13, 10)
        with patch.object(ds, "_local_trade_dates") as local, \
             patch.object(ds, "find_function") as remote, \
             patch.object(tailpick, "watch_check") as watch:
            scheduler._scheduler.get_job("tailpick_watch").func()
            local.assert_not_called()
            remote.assert_not_called()
            watch.assert_not_called()

    def test_expired_calendar_and_retry(self):
        self.clock.now.return_value = datetime(2027, 1, 4, 9)
        with patch.object(ds, "_local_trade_dates", return_value=("20260105", "20261231", set())), \
             patch.object(ds, "cache", ds.TTLCache()), patch.object(ds, "find_function") as remote, \
             patch.object(ds.time, "time", return_value=0) as clock:
            remote.return_value = (lambda: pd.DataFrame({"trade_date": ["2026-12-31"]}), "test")
            self.assertFalse(ds.is_trading_day())
            self.assertFalse(ds.is_trading_day())
            remote.assert_called_once()
            clock.return_value = 121
            remote.return_value = (lambda: pd.DataFrame({"trade_date": ["2026-12-31", "2027-01-04"]}), "test")
            self.assertTrue(ds.is_trading_day())
            self.assertTrue(ds.is_trading_day())
            self.assertEqual(remote.call_count, 2)
            self.clock.now.return_value = datetime(2027, 1, 5, 9)
            remote.side_effect = RuntimeError("offline")
            self.assertFalse(ds.is_trading_day())

    def test_shanghai_date_and_trading_day_preopen(self):
        self.assertEqual(self.run_jobs(datetime(2026, 12, 11, 16, tzinfo=timezone.utc)), [0] * 4)
        self.assertEqual(self.run_jobs(datetime(2026, 12, 14, 9, 20, tzinfo=ZoneInfo("Asia/Shanghai"))),
                         [1, 2, 1, 1])


if __name__ == "__main__":
    unittest.main()
