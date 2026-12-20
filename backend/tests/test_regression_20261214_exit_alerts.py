"""持仓纪律离线验证，不启动调度器，不投递邮件。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, scheduler, sellwatch as sw


class ExitAlerts(unittest.TestCase):
    def setUp(self):
        s = ExitStack()
        self.addCleanup(s.close)
        self.cfg = config.AppConfig(holdings=['000668'])
        self.cfg.notification = [config.NotifierConfig(id='mock', enabled=True)]
        self.hist = pd.DataFrame(dict(date=pd.bdate_range(end='2026-12-11', periods=60).strftime('%Y-%m-%d'),
                                      close=10., high=10., low=9.8, volume=100., pct_change=0.))
        self.q = dict(price=11., pre_close=10., open=10., high=11., low=10., volume_ratio=1.1,
                      quote_time='20261214144500', volume=150.)
        self.row = {'代码': '000668', '首次封板时间': '143500', '最新价': 11.}
        clock = s.enter_context(patch.object(ds, 'datetime', wraps=datetime))
        self.clock = clock
        clock.now.return_value = datetime(2026, 12, 14, 14, 45, 3)
        s.enter_context(patch.object(sw, 'state', sw.SellState()))
        s.enter_context(patch.object(ds, 'cache', ds.TTLCache()))
        for mod, key, value in [(sw, 'effective_config', self.cfg), (scheduler, 'load_config', self.cfg),
                                (ds, 'spot_quote_map', {'000668': self.q}), (ds, 'stock_history', self.hist),
                                (ds, 'stock_code_names', {'000668': '测试'}),
                                (ds, 'find_function', (lambda date: pd.DataFrame([self.row]), 'pool')),
                                (scheduler.signalstore, 'record_batch', None)]:
            s.enter_context(patch.object(mod, key, return_value=value))
        self.broadcast = scheduler.notifier.broadcast
        self.mail = s.enter_context(patch.object(scheduler.notifier, 'broadcast', return_value=[]))
        self.notice = s.enter_context(patch.object(scheduler.notifications, 'add'))

    def test_downtrend_morning_uses_only_completed_bars_and_notifies_once(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 10, 0, 2)
        self.q.update(quote_time='20261214100000', open=10.5, low=10.5)
        self.hist['close'] = [10 + (59 - i) * .02 for i in range(60)]
        self.hist.loc[60] = dict(date='2026-12-14', close=11., high=11., low=10., volume=150., pct_change=10.)
        result = scheduler.run_sell_alert('intraday')
        self.assertEqual([x['strategy'] for x in result['signals']], ['下跌趋势涨停'])
        self.assertIn('要跑', result['title'])
        self.assertIn('MA20 10.19', self.mail.call_args.args[2])
        self.assertIn('下跌趋势涨停', self.notice.call_args.args[1])
        from app import notifier
        title, body, rows = self.mail.call_args.args[1:4]
        message = notifier._build_message(config.NotifierConfig(id='test', mail_from='test@example.invalid'),
                                          title, body, rows, ['user@example.invalid'])
        for part in message.iter_parts():
            self.assertIn('下跌趋势涨停', part.get_content())
            self.assertIn('要跑', part.get_content())
        scheduler.run_sell_alert('intraday')
        self.mail.assert_called_once()
        # 涨停池查询（尾盘拉涨停/封单薄弱通道，v2.0.28+）允许调用；
        # 核心语义是下跌趋势涨停只用已完成日线，不因实时涨停池而改变判定。
        calls = [c.args[0] if c.args else "" for c in ds.find_function.call_args_list]
        self.assertTrue(all(name == "stock_zt_pool_em" for name in calls), str(calls))

    def test_confirm_alert_delivers_all_rules_through_smtp_without_network(self):
        self.cfg.sell.notify_times = 2
        self.cfg.notification = [config.NotifierConfig(
            id='test', enabled=True, smtp_host='smtp.example.invalid', smtp_user='sender@example.invalid',
            mail_to='user@example.invalid', smtp_password='test-password',
        )]
        self.hist['close'] = [10 + (59 - i) * .02 for i in range(60)]
        self.q.update(volume_ratio=.8, quote_time='20261214144500')
        fake_server = unittest.mock.MagicMock()
        connect = unittest.mock.MagicMock(return_value=fake_server)
        self.mail.side_effect = self.broadcast
        with patch.object(scheduler.notifier, '_connect', connect), \
                patch.object(scheduler.notifier, '_log'):
            result = scheduler.run_sell_alert('confirm')

        self.assertEqual(result['notify_times'], 2)
        self.assertEqual(connect.call_count, 2)  # each successful send stops at the first negotiated mode
        self.assertEqual(fake_server.send_message.call_count, 2)
        messages = [call.args[0] for call in fake_server.send_message.call_args_list]
        recipients = [call.kwargs['to_addrs'] for call in fake_server.send_message.call_args_list]
        self.assertEqual(recipients, [['user@example.invalid'], ['user@example.invalid']])
        for message in messages:
            text = '\n'.join(part.get_content() for part in message.walk() if part.get_content_type() in ('text/plain', 'text/html'))
            self.assertIn('测试', text)
            self.assertIn('000668', text)
            self.assertIn('尾盘拉涨停', text)
            self.assertNotIn('高位缩量上涨', text)
            self.assertIn('下跌趋势涨停', text)
            self.assertIn('要跑', text)
            self.assertIn('14:35', text)
            self.assertIn('+10.00%', text)
            self.assertNotIn('操作纪律', text)
        scheduler.run_sell_alert('confirm')
        self.assertEqual(fake_server.send_message.call_count, 2)

    def test_downtrend_requires_continuous_history_configured_slope_and_seal(self):
        self.q.update(open=10.5, low=10.5)
        self.row['首次封板时间'] = '100000'
        self.hist['close'] = [10 + (59 - i) * .02 for i in range(60)]
        for hist in (self.hist.tail(24), self.hist.drop(40), self.hist.iloc[:-1], None):
            with patch.object(ds, 'stock_history', return_value=hist):
                self.assertFalse(sw.scan()['signals'])
        self.cfg.sell.ma20_slope = -.02
        self.assertFalse(sw.scan()['signals'])
        self.cfg.sell.ma20_slope = -.005
        self.q['price'] = 10.99
        self.assertFalse(sw.scan()['signals'])
        self.q['price'] = 11.
        self.hist['close'] = [10 - (59 - i) * .02 for i in range(60)]
        self.assertFalse(sw.scan()['signals'])

    def test_downtrend_and_late_seal_are_independent(self):
        self.hist['close'] = [10 + (59 - i) * .02 for i in range(60)]
        sw.state.confirm_peak['000668'] = (11., 11.)
        result = sw.scan('confirm')
        self.assertEqual({x['strategy'] for x in result['signals']}, {'尾盘拉涨停', '下跌趋势涨停'})

    def test_coverage_tracks_current_holding_codes_and_missing_quotes(self):
        self.cfg.holdings.append('600001')
        sw.scan()
        self.assertEqual(sw.status()['checked_count'], 1)
        self.assertEqual(sw.status()['scan_date'], '20261214')
        self.cfg.holdings = ['600001']
        self.assertEqual(sw.status()['checked_count'], 0)
        self.cfg.holdings = ['000668']
        self.q['quote_time'] = '20261211150000'
        sw.scan()
        self.assertEqual(sw.status()['checked_count'], 0)

    def test_minute_quote_loss_and_recovery_after_full_scan(self):
        sw.scan()
        self.assertEqual(sw.status()['checked_count'], 1)
        self.q['quote_time'] = '20261214144000'
        sw.scan(price_only=True)
        self.assertEqual(sw.status()['missing_quotes'], ['000668'])
        self.assertEqual(sw.status()['checked_count'], 0)
        self.q['quote_time'] = '20261214144500'
        sw.scan(price_only=True)
        self.assertEqual(sw.status()['checked_count'], 1)

    def test_late_first_seal_alone(self):
        r = scheduler.run_sell_alert('intraday')
        self.assertEqual([x['strategy'] for x in r['signals']], ['尾盘拉涨停'])
        self.assertIn('要跑', r['title'])
        self.assertIn('14:35', self.mail.call_args.args[2])
        self.assertIn('要跑', self.notice.call_args.args[1])
        self.assertEqual(sw.latest()[0]['quote_time'], self.q['quote_time'])
        scheduler.run_sell_alert('intraday')
        self.mail.assert_called_once()

    def test_manual_preview_preserves_automatic_notification(self):
        from app import main
        self.assertEqual(main.sell_scan()['data']['new_count'], 1)
        self.mail.assert_not_called()
        self.assertFalse(sw.state.sent_keys)
        self.assertEqual(len(sw.latest()), 1)
        scheduler.run_sell_alert('intraday')
        self.mail.assert_called_once()
        self.assertEqual(len(sw.latest()), 1)
        self.assertEqual(scheduler.signalstore.record_batch.call_args.args[0][0]['strategy'], '尾盘拉涨停')

    def test_no_early_missing_future_or_open_board(self):
        for tm in ['093500', '', '144600', '143099']:
            self.row['首次封板时间'] = tm
            with patch.object(ds, 'cache', ds.TTLCache()):
                self.assertFalse(sw.scan()['signals'])
        self.row['首次封板时间'] = '143000'
        self.q['price'] = 10.99
        self.assertFalse(sw.scan()['signals'])
        self.q.update(price=11., quote_time='20261211150000')
        self.assertFalse(sw.scan()['signals'])

    def test_high_shrink_independent_and_not_blocked_by_other_exit(self):
        self.q.update(price=10.2, high=10.3, volume_ratio=.75)
        sw.state.confirm_peak['000668'] = (11., 10.2)
        r = scheduler.run_sell_alert('confirm')
        self.assertEqual([x['strategy'] for x in r['signals']], ['高位缩量上涨'])
        self.assertEqual(r['signals'][0]['level'], '观察')
        self.assertFalse(r['signals'][0].get('exit_alert'))
        self.assertEqual(self.mail.call_count, 1)
        self.assertNotIn('卖出', r['title'])
        self.assertNotIn('要跑', self.mail.call_args.args[2])
        self.assertFalse(scheduler.signalstore._recordable(self.mail.call_args.args[3][0]))
        scheduler.run_sell_alert('intraday')
        self.mail.assert_called_once()
        self.assertIn('0.75', self.notice.call_args_list[0].args[1])
        ds.find_function.assert_not_called()

    def test_independent_exit_takes_priority_over_observation(self):
        self.q['volume_ratio'] = .8
        self.assertEqual({x['strategy'] for x in sw.scan('confirm')['signals']}, {'尾盘拉涨停'})
        self.assertFalse(sw.state.confirm_peak)

    def test_mixed_alert_keeps_observation_out_of_repeated_confirmations(self):
        self.cfg.sell.notify_times = 2
        self.cfg.holdings.append('600171')
        ds.spot_quote_map.return_value['600171'] = {**self.q, 'price': 10.4, 'high': 10.5, 'volume_ratio': .83}
        scheduler.run_sell_alert('confirm')
        self.assertEqual(self.mail.call_count, 3)
        for call in self.mail.call_args_list[:2]:
            self.assertIn('卖出', call.args[1])
            self.assertNotIn('600171', str(call.args[2:]))
        self.assertIn('持仓观察', self.mail.call_args.args[1])
        self.assertNotIn('000668', str(self.mail.call_args.args[2:]))
        self.assertNotIn('600171', str(scheduler.signalstore.record_batch.call_args))

    def test_follow_two_sessions_even_when_volume_recovers(self):
        self.hist.loc[60] = dict(date='2026-12-11', close=10., high=10., low=9.8, volume=100., pct_change=0.)
        self.hist.loc[:60, 'date'] = pd.bdate_range(end='2026-12-11', periods=61).strftime('%Y-%m-%d')
        self.hist.loc[60, ['close', 'volume']] = [10.5, 80.]
        self.q.update(pre_close=10.5, price=10.9, high=10.95, low=10.5, volume_ratio=1.6)
        result = scheduler.run_sell_alert('intraday')
        self.assertEqual(result['signals'][0]['level'], '观察')
        self.assertIn('2026-12-11', result['signals'][0]['reasons'][0])
        self.assertFalse(sw.scan('confirm')['signals'])
        self.hist.loc[61] = dict(date='2026-12-14', close=10.9, high=11., low=10.5, volume=150., pct_change=3.81)
        self.clock.now.return_value = datetime(2026, 12, 15, 10, 0, 3)
        self.q.update(quote_time='20261215100000', pre_close=10.9, price=11.2, high=11.2)
        self.assertEqual(sw.scan()['signals'][0]['level'], '观察')
        self.hist.loc[62] = dict(date='2026-12-15', close=11.2, high=11.2, low=11., volume=150., pct_change=2.75)
        self.clock.now.return_value = datetime(2026, 12, 16, 10, 0, 3)
        self.q.update(quote_time='20261216100000', pre_close=11.2, price=11.3, high=11.3)
        self.assertFalse(sw.scan()['signals'])

    def test_no_false_shrink_or_low_rank(self):
        self.q['high'] = 10.1  # 隔离冲高回落，单测缩量和价格分位
        for vr in [None, 0, 1, 1.5, float('nan')]:
            self.q.update(price=10.1, volume_ratio=vr, volume=1.)
            self.assertFalse(sw.scan()['signals'])
        self.q.update(price=10., volume_ratio=.6)
        self.assertFalse(sw.scan()['signals'])
        self.q['price'] = 10.1
        self.hist.loc[:17, 'close'] = 12.
        self.assertFalse(sw.scan()['signals'])
        self.cfg.holdings = []
        self.q['price'] = 11.
        self.assertFalse(sw.scan()['signals'])


if __name__ == '__main__':
    unittest.main()
