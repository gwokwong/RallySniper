"""取消持有后不发送旧扫描结果；隔离配置、行情与SMTP。"""
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, main, scheduler, sellwatch as sw


class CancelHoldingAlerts(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        self.cfg = config.AppConfig(holdings=['600001', '600002'],
                                    holding_costs={'600001': 10, '600002': 20},
                                    watchlist=['600001', '600002'])
        self.cfg.notification = [config.NotifierConfig(enabled=True)]
        self.patch(config, '_config', self.cfg)
        self.patch(config, 'CONFIG_FILE', Path(temp) / 'config.json')
        self.patch(sw, 'state', sw.SellState())
        self.notice = self.patch(scheduler.notifications, 'add')
        self.mail = self.patch(scheduler.notifier, 'broadcast', return_value=[{'success': True}])
        self.record = self.patch(scheduler.signalstore, 'record_batch')

    def signal(self, code='600001', level='确认'):
        return dict(code=code, name='测试'+code, strategy='破位', level=level,
                    reasons=['测试依据'], price=9, change_pct=-5, date='2026-12-18', time='14:50')

    def scan_result(self, rows):
        return dict(success=True, signals=rows, new_count=len(rows))

    def test_cancel_during_scan_suppresses_risk_and_watch_mail(self):
        for level in ('确认', '观察'):
            with self.subTest(level=level):
                self.cfg.holdings = ['600001', '600002']
                def scan(*args, **kwargs):
                    main.holdings_remove('600001')
                    return self.scan_result([self.signal(level=level)])
                with patch.object(sw, 'scan', side_effect=scan):
                    result = scheduler.run_sell_alert('confirm')
                self.assertEqual(result['signals'], [])
                self.assertEqual(result['new_count'], 0)
        self.mail.assert_not_called()
        self.notice.assert_not_called()
        self.record.assert_not_called()

    def test_cancel_after_first_mail_stops_repeat(self):
        def sent(*args, **kwargs):
            main.holdings_remove('600001')
            return [{'success': True}]
        self.mail.side_effect = sent
        with patch.object(sw, 'scan', return_value=self.scan_result([self.signal()])):
            result = scheduler.run_sell_alert('confirm')
        self.mail.assert_called_once()
        self.assertEqual(result['notify_times'], 1)

    def test_repeat_rebuilds_body_and_table_for_remaining_holdings(self):
        self.mail.side_effect = lambda *a, **kw: (main.holdings_remove('600001') or [])
        rows = [self.signal(), self.signal('600002')]
        with patch.object(sw, 'scan', return_value=self.scan_result(rows)):
            scheduler.run_sell_alert('confirm')
        self.assertEqual(self.mail.call_count, 2)
        _, title, body, table = self.mail.call_args.args
        self.assertIn('1 只', title)
        self.assertNotIn('600001', body)
        self.assertEqual([r['code'] for r in table], ['600002'])

    def test_cancel_while_recording_drops_later_mail(self):
        self.record.side_effect = lambda *a, **kw: main.holdings_remove('600001')
        with patch.object(sw, 'scan', return_value=self.scan_result([self.signal()])):
            result = scheduler.run_sell_alert('confirm')
        self.mail.assert_not_called()
        self.notice.assert_not_called()
        self.assertEqual(result['notify_times'], 0)

    def test_cancel_clears_transient_state_and_cost_but_keeps_watchlist(self):
        sw.state.signals = [self.signal(), self.signal('600002')]
        sw.state.sent_keys = {'20261218:confirm:600001:破位', '20261218:confirm:600002:破位'}
        sw.state.checked_codes = {'600001', '600002'}
        sw.state.quoted_codes = {'600001', '600002'}
        sw.state.structures = {'600001': '旧结构', '600002': '保留结构'}
        sw.state.confirm_peak = {'600001': (10, 9), '600002': (20, 18)}
        main.holdings_remove('600001')
        self.assertEqual(self.cfg.holdings, ['600002'])
        self.assertNotIn('600001', self.cfg.holding_costs)
        self.assertIn('600001', self.cfg.watchlist)
        self.assertEqual([s['code'] for s in sw.latest()], ['600002'])
        for field in ('checked_codes', 'quoted_codes', 'structures', 'confirm_peak'):
            self.assertNotIn('600001', getattr(sw.state, field))
        self.assertFalse(any(':600001:' in key for key in sw.state.sent_keys))
        config._config = None
        self.assertEqual(config.load_config().holdings, ['600002'])
        self.assertNotIn('600001', config.load_config().holding_costs)

    def test_unchanged_holdings_keep_two_confirmations(self):
        with patch.object(sw, 'scan', return_value=self.scan_result([self.signal()])):
            result = scheduler.run_sell_alert('confirm')
        self.assertEqual(self.mail.call_count, 2)
        self.assertEqual(result['notify_times'], 2)


if __name__ == '__main__':
    unittest.main()
