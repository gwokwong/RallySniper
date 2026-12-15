"""盘前缓存补查、失效提示，不联网、不实际投递。"""
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auctionbuy, config, datasource as ds, replay, scheduler


class Preopen(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.mock = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.mock(config, '_config', config.AppConfig())
        self.mock(ds, 'effective_trading_date', return_value={'date': '20261214', 'market_status': 'pre_open'})
        self.mock(ds, 'market_status', return_value={'status': 'pre_open', 'time': '09:25:00'})
        self.cache = self.mock(replay, 'cache_status', return_value={'codes': 5222, 'end_date': '2026-12-11'})
        self.email = self.mock(scheduler, '_system_email')

    def test_check_recognizes_stale_cache_even_with_5222_files(self):
        self.mock(ds, 'health', return_value={})
        self.mock(urllib.request, 'urlopen', side_effect=OSError())
        self.assertFalse(scheduler.run_daily_check()['checks'][1]['ok'])
        self.assertIn('2026-12-14', self.email.call_args.args[1])
        self.cache.return_value['end_date'] = '2026-12-14'
        self.assertTrue(scheduler.run_daily_check()['checks'][1]['ok'])

    def test_only_refresh_stale_cache_and_never_use_today_preopen(self):
        refresh = self.mock(replay, 'refresh')
        scheduler._repair_kline_job()
        refresh.assert_called_once_with(end_date='20261214')
        self.cache.return_value['end_date'] = '2026-12-14'
        scheduler._repair_kline_job()
        refresh.assert_called_once()

    def test_target_changes_at_close_not_at_open(self):
        eff = ds.effective_trading_date.return_value
        eff.update(date='20261215', previous_date='20261214')
        for status in ('trading', 'lunch'):
            eff['market_status'] = status
            self.assertEqual(replay.completed_date(), '20261214')
        eff['market_status'] = 'after_hours'
        self.assertEqual(replay.completed_date(), '20261215')

    def test_restart_repairs_missed_close_without_refreshing_during_trading(self):
        self.mock(scheduler.threading, 'Thread', side_effect=lambda target, **kw: type('Inline', (), {'start': staticmethod(target)}))
        self.mock(ds, 'stock_history')
        refresh = self.mock(replay, 'refresh')
        ds.market_status.return_value['status'] = 'trading'
        scheduler._warm_caches(delay=0)
        refresh.assert_not_called()
        ds.market_status.return_value['status'] = 'after_hours'
        scheduler._warm_caches(delay=0)
        refresh.assert_called_once_with(end_date='20261214')

    def test_repair_and_last_attempt_schedules_survive_config_refresh(self):
        self.mock(scheduler, '_scheduler', None)
        self.mock(scheduler, '_warm_caches')
        start = scheduler.BackgroundScheduler.start
        self.mock(scheduler.BackgroundScheduler, 'start', lambda s: start(s, paused=True))
        config._config.scan.auction_buy_enabled = True
        scheduler.start()
        self.addCleanup(scheduler.stop)
        for _ in range(2):
            job = scheduler._scheduler.get_job
            self.assertIn("hour='8,20', minute='30'", str(job('kline_repair').trigger))
            for name in ('auction_buy_prepare', 'lanban_auction', 'early_review'):
                self.assertFalse(job(name).kwargs['final'])
                self.assertTrue(job(name + '_retry').kwargs['final'])
            scheduler.refresh()

    def test_missing_preparation_recovers_before_last_quote_check(self):
        check = self.mock(auctionbuy, 'check', side_effect=[
            {'success': False, 'needs_prepare': True}, {'success': True}])
        prepare = self.mock(auctionbuy, 'prepare', return_value={'success': True})
        scheduler._lanban_auction_job(final=True)
        prepare.assert_called_once()
        self.assertEqual(check.call_count, 2)
        self.email.assert_not_called()

    def test_map_explains_failure_instead_of_silent_return(self):
        self.mock(scheduler.patternwatch, 'war_map', return_value={'success': False, 'error': '上一交易日日线未更新'})
        scheduler._war_map_job()
        self.email.assert_called_once()
        self.assertIn('作战地图', self.email.call_args.args[0])
        self.assertIn('日线未更新', self.email.call_args.args[1])

    def test_auction_failure_report_only_after_last_attempt(self):
        check = self.mock(auctionbuy, 'check', return_value={'success': False, 'reason': '今日候选未预计算'})
        scheduler._lanban_auction_job()
        self.email.assert_not_called()
        scheduler._lanban_auction_job(final=True)
        self.assertIn('今日候选未预计算', self.email.call_args.args[1])
        check.return_value = {'success': True}
        scheduler._early_review_job(final=True)
        self.email.assert_called_once()

    def test_old_history_does_not_replace_cached_bars_or_count_as_updated(self):
        with tempfile.TemporaryDirectory() as temp:
            self.mock(replay, 'CACHE_DIR', Path(temp))
            self.mock(replay, '_load_bars')
            self.mock(replay, '_cleanup_replay_cache')
            self.mock(ds, 'stock_code_names', return_value={'000001': '参考股'})
            self.mock(ds, 'stock_history', return_value=pd.DataFrame({'date': ['2026-12-11']}))
            path = Path(temp) / '000001.csv'
            path.write_text('date,close\n2026-12-11,10\n')
            with patch.object(replay, 'threading') as threads:
                threads.Thread.side_effect = lambda target, daemon: unittest.mock.Mock(start=target)
                replay.refresh(end_date='20261214')
            self.assertEqual(replay._refresh_progress['fail'], 1)
            self.assertIn('2026-12-11,10', path.read_text())

    def test_stale_primary_history_falls_back_to_fresh_source(self):
        def bars(end):
            return pd.DataFrame(dict(date=pd.bdate_range(end=end, periods=60).strftime('%Y-%m-%d'),
                                     open=10., close=10., high=10., low=10., volume=100.))

        self.mock(ds, 'cache', ds.TTLCache())
        self.mock(ds, 'find_function', side_effect=[(lambda **kw: bars('2026-12-11'), 'em'),
                                                    (lambda **kw: bars('2026-12-14'), 'tx')])
        hist = ds.stock_history('000001', days=260)
        self.assertEqual(hist['date'].iloc[-1], '2026-12-14')


if __name__ == '__main__':
    unittest.main()
