"""盘中报价预警，隔离行情、邮件和信号记录。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, scheduler, sellwatch as sw


class IntradayAlerts(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(holdings=['600001'], notification=[config.NotifierConfig(enabled=True)])
        self.patch(config, '_config', self.cfg)
        self.patch(sw, 'state', sw.SellState())
        self.patch(ds, 'cache', ds.TTLCache())
        self.clock = self.patch(ds, 'datetime', wraps=datetime)
        self.clock.now.return_value = datetime(2026, 12, 15, 10, 1, 5)
        self.q = dict(name='测试', pre_close=10., price=9.7, high=10., quote_time='20261215100100')
        self.spot = self.patch(ds, 'spot_quote_map', return_value={'600001': self.q})
        self.hist = self.patch(ds, 'stock_history', return_value=None)
        self.patch(ds, 'stock_code_names', return_value={})
        self.patch(scheduler.signalstore, 'record_batch')
        self.notice = self.patch(scheduler.notifications, 'add')
        self.mail = self.patch(scheduler.notifier, 'broadcast', return_value=[{'success': True}])

    def test_price_stages_without_history_and_no_repeat_on_rebound(self):
        for price, count in [(9.71, 0), (9.70, 1), (9.60, 1), (9.50, 2), (9.20, 3), (9.55, 3)]:
            self.q['price'] = price
            scheduler.run_sell_alert('intraday')
            self.assertEqual(self.mail.call_count, count, price)
            self.assertEqual(self.notice.call_count, count)
        self.assertIn('急跌破位', self.mail.call_args.args[2])
        self.assertEqual(sw.status()['checked_count'], 0)
        self.assertFalse(sw.scan('confirm')['signals'])

    def test_gap_does_not_send_lower_stages_after_recovery(self):
        for price in (9.1, 9.5, 9.7):
            self.q['price'] = price
            scheduler.run_sell_alert('intraday')
        self.mail.assert_called_once()
        self.assertEqual(len(sw.latest()), 1)

    def test_mixed_notification_marks_only_upgraded_rows(self):
        self.cfg.holdings.append('600002')
        self.spot.return_value['600002'] = dict(self.q, price=9.5)
        scheduler.run_sell_alert('intraday', price_only=True)
        title, body, rows = self.mail.call_args.args[1:]
        self.assertEqual([r['stage_label'] for r in rows], ['预警·日内下跌', '风险升级·日内下跌'])
        self.assertEqual(self.notice.call_args.args[2], rows)
        self.assertIn('风险升级·日内下跌', scheduler.notifier.build_email_html(title, body, rows))

    def test_positive_pullback_preview_and_upgrade(self):
        self.q.update(high=11., price=10.67, open=10.9)
        self.assertEqual(sw.scan(preview=True)['signals'][0]['strategy'], '冲高回落')
        self.assertFalse(sw.state.sent_keys)
        scheduler.run_sell_alert('intraday')
        self.assertIn('11.00', self.mail.call_args.args[2])
        self.assertEqual(len(sw.latest()), 1)
        self.q['price'] = 10.45
        scheduler.run_sell_alert('intraday')
        self.assertIn('升级', self.mail.call_args.args[1])
        self.assertEqual(self.mail.call_count, 2)
        self.assertEqual(sw.latest()[0]['time'], '10:01')
        self.assertFalse(sw.latest()[0].get('exit_alert'))
        self.assertFalse(sw.scan('confirm')['signals'])

    def test_minute_job_skips_history_and_respects_trading_hours(self):
        scheduler._sell_job('intraday', minute_tick=True)
        self.mail.assert_called_once()
        self.hist.assert_not_called()
        self.clock.now.return_value = datetime(2026, 12, 15, 10, 5)
        self.q['quote_time'] = '20261215100500'
        scheduler._sell_job('intraday', minute_tick=True)
        self.hist.assert_called_once()
        self.mail.assert_called_once()
        for hour in (8, 12, 16):
            self.clock.now.return_value = datetime(2026, 12, 15, hour, 1)
            scheduler._sell_job('intraday', minute_tick=True)
        self.assertEqual(self.spot.call_count, 2)

    def test_close_window_only_runs_full_scan_once(self):
        self.clock.now.return_value = datetime(2026, 12, 15, 14, 56)
        self.q['quote_time'] = '20261215145600'
        scheduler._sell_job('intraday', minute_tick=True)
        scheduler._sell_job('intraday')
        self.spot.assert_called_once()
        self.hist.assert_called_once()
        self.mail.assert_called_once()

    def test_missing_quotes_reported_and_recovery_does_not_hide_alerts(self):
        self.cfg.holdings.append('600002')
        self.q.update(high=10.8, price=9.45)
        result = scheduler.run_sell_alert('intraday', price_only=True)
        self.assertEqual({r['strategy'] for r in result['signals']}, {'日内下跌', '冲高回落'})
        self.assertEqual(sw.status()['missing_quotes'], ['600002'])
        self.assertIsNotNone(sw.status()['last_price_check'])
        self.spot.return_value['600002'] = dict(self.q, price=10., high=10.)
        scheduler.run_sell_alert('intraday', price_only=True)
        self.assertEqual(sw.status()['missing_quotes'], [])
        self.mail.assert_called_once()

    def test_disabled_and_thick_profit_tier(self):
        self.cfg.sell.enabled = False
        scheduler._sell_job('intraday', minute_tick=True)
        self.spot.assert_not_called()
        self.cfg.sell.enabled = True
        self.cfg.sell.tier_enabled = True
        self.cfg.holding_costs['600001'] = 6.
        self.q['price'] = 9.1
        self.assertEqual(sw.scan()['signals'][0]['strategy'], '日内下跌')
        self.cfg.sell.price_alert_enabled = False
        self.q['price'] = 8.8
        self.assertEqual(sw.scan()['signals'][0]['strategy'], '急跌破位')

    def test_reject_stale_missing_or_invalid_high_and_false_positive_drop(self):
        for stamp in ['20261215095900', '20261214100100', '20261215100200']:
            self.q.update(quote_time=stamp, price=9.1)
            self.assertFalse(sw.scan()['signals'])
        for high in [None, float('inf'), 10.5, 11.]:
            self.q.update(quote_time='20261215100100', high=high, price=10.8, open=10.9)
            self.assertFalse(sw.scan()['signals'])

    def test_switch_thresholds_and_new_day(self):
        self.cfg.sell.price_alert_enabled = False
        self.assertFalse(sw.scan()['signals'])
        self.cfg.sell.price_alert_enabled = True
        self.cfg.sell.price_warn_pct = 4
        self.assertFalse(sw.scan()['signals'])
        self.q['price'] = 9.6
        self.assertEqual(sw.scan()['new_count'], 1)
        self.q['quote_time'] = '20261216100100'
        self.clock.now.return_value = datetime(2026, 12, 16, 10, 1, 5)
        self.assertEqual(sw.scan()['new_count'], 1)
        with self.assertRaises(ValueError):
            config.SellConfig(price_warn_pct=5, price_escalate_pct=4)


if __name__ == '__main__':
    unittest.main()
