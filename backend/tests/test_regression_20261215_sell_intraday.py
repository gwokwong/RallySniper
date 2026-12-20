"""盘中报价预警，隔离行情、邮件和信号记录。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, mainwave, scheduler, sellwatch as sw


class IntradayAlerts(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        # 关闭主动止盈通道（2026-12-19 新增）：本测试专注破位/回落原逻辑，
        # spike 通道由 test_regression_20261219_spike_takeprofit.py 单独覆盖，避免报价桩误命中。
        self.cfg = config.AppConfig(holdings=['600001'], sell=config.SellConfig(spike_enabled=False),
                                    notification=[config.NotifierConfig(enabled=True)])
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

    def test_same_stock_combines_drop_and_pullback_in_one_notification_row(self):
        self.cfg.holdings = ['600664']
        self.spot.return_value = {'600664': dict(self.q, name='哈药股份', pre_close=5.21,
                                                 price=5., high=5.39, volume_ratio=1.35)}
        scheduler.run_sell_alert('intraday', price_only=True)
        title, body, rows = self.mail.call_args.args[1:]
        self.assertEqual(len(rows), 1)
        self.assertIn('1 只', title)
        self.assertEqual(body.count('600664'), 1)
        self.assertEqual(rows[0]['strategy'], '日内下跌、冲高回落')
        self.assertIn('风险升级', rows[0]['stage_label'])
        self.assertNotIn('首次预警', body)
        html = scheduler.notifier.build_email_html(title, body, rows)
        self.assertEqual(html.split('<tbody>')[1].count('600664'), 1)
        for reason in ('下跌 4.03%', '回落 7.24%'):
            self.assertIn(reason, body)
            self.assertIn(reason, ' '.join(rows[0]['reasons']))
        self.assertEqual(self.notice.call_args.args[2], rows)
        self.assertEqual(len(scheduler.signalstore.record_batch.call_args.args[0]), 2)

    def setup_hayao(self):
        self.cfg.holdings = ['600664']
        self.q.update(name='哈药股份', pre_close=5.21, price=5.04, high=5.39, volume_ratio=.87)
        self.spot.return_value = {'600664': self.q}
        close = pd.Series([4.7] * 24 + [4.94, 4.96, 4.71, 4.67, 5.14, 4.84, 4.99, 5.05, 5.21])
        self.hist.return_value = pd.DataFrame(dict(
            date=pd.bdate_range(end='2026-12-14', periods=len(close)).strftime('%Y-%m-%d'),
            close=close, high=close, low=close, volume=100., pct_change=close.pct_change() * 100))

    def test_limit_break_at_1445_only_and_sends_once_per_batch(self):
        self.setup_hayao()
        self.hist.return_value.loc[28, 'low'] = 4.96
        self.assertIn('14:45', sw.status()['times'])
        levels = sw.position_plan('600664', 5.2)['levels']
        self.assertEqual(levels['confirm_close'], 5.14)
        self.assertEqual([levels[k] for k in ('support', 'life_line', 'soft_stop', 'hard_stop')], [5.05] * 4)
        self.clock.now.return_value = datetime(2026, 12, 15, 14, 45)
        self.q.update(quote_time='20261215144300')
        scheduler._sell_job('limit')  # 过期行情
        self.q.update(quote_time='20261215144459', price=5.05)
        scheduler._sell_job('limit')
        self.mail.assert_not_called()
        self.q.update(price=5.04)
        for _ in range(2):
            scheduler._sell_job('limit')
        self.assertEqual(self.mail.call_count, self.cfg.sell.notify_times)
        title, body, rows = self.mail.call_args_list[0].args[1:]
        self.assertIn('14:45', title)
        self.assertNotIn('收盘价', body)
        self.assertIn('5.05', body)
        self.assertIn('5.04', body)
        self.assertEqual([r['stage_label'] for r in rows], ['确认·涨停日中点跌破'])
        self.assertFalse(sw.scan('confirm')['signals'])
        self.assertNotIn('涨停日中点跌破', [r['strategy'] for r in sw.scan()['signals']])
        self.clock.now.return_value = datetime(2026, 12, 15, 15, 5)
        self.q.update(quote_time='20261215150000')
        scheduler._sell_job('close')
        self.assertEqual(self.mail.call_count, self.cfg.sell.notify_times)

    def test_intraday_break_recovered_before_review(self):
        self.setup_hayao()
        self.hist.return_value.loc[28, 'low'] = 4.96
        self.q.update(price=5.22, low=5.05, high=5.22, volume_ratio=1.2)
        self.assertFalse(sw.scan()['signals'])
        self.q['low'] = 5.04
        signal, = sw.scan()['signals']
        self.assertIn('跌破后收回', signal['reasons'][0])
        self.assertIn('5.05', signal['reasons'][0])
        self.assertIsNone(sw._limit_close_break('600664', '哈药股份', self.q, self.hist.return_value, 'limit'))

    def test_limit_close_shrink_watch_then_warning(self):
        self.setup_hayao()
        self.q.update(price=5.12, high=5.21)
        result = scheduler.run_sell_alert('intraday')
        self.assertEqual([s['level'] for s in result['signals']], ['观察'])
        self.assertNotIn('卖出', result['title'])
        self.assertNotIn('上涨', result['title'])
        self.assertIn('MA10', self.mail.call_args.args[2])
        self.q.update(volume_ratio=1.2)
        self.assertEqual([s['level'] for s in sw.scan()['signals']], ['预警'])

    def test_limit_close_no_repeat_or_fallback_and_no_other_rules(self):
        self.setup_hayao()
        self.clock.now.return_value = datetime(2026, 12, 15, 14, 45)
        self.q.update(quote_time='20261215144500', price=4.9, pre_close=5.10)
        self.hist.return_value.loc[32, 'close'] = 5.10
        self.assertFalse(sw.scan('limit')['signals'])  # 昨日已在确认价下方
        self.hist.return_value['pct_change'] = 0.
        self.assertFalse(sw.scan('limit')['signals'])  # 无涨停，不用 MA10 代替

    def test_structure_uses_prior_high_and_distinguishes_close(self):
        self.setup_hayao()
        self.hist.return_value.loc[25, 'high'] = 5.34
        self.cfg.strategy_rules.box_days = 20
        self.q.update(open=5.20, low=4.99)
        scheduler.run_sell_alert('intraday')
        title, body, rows = self.mail.call_args.args[1:]
        self.assertEqual(len(rows), 1)
        self.assertEqual(body.count('箱顶 5.34'), 1)
        self.assertIn('冲高回落', body)
        self.assertNotIn('假阴真阳', body)
        self.assertNotIn('收盘突破', body)
        self.clock.now.return_value = datetime(2026, 12, 15, 15, 5)
        self.q.update(quote_time='20261215150000')
        self.hist.return_value.loc[33] = dict(date='2026-12-15', close=5.04, high=5.39,
                                               low=4.99, volume=100., pct_change=-3.26)
        scheduler._sell_job('close')
        self.mail.assert_called_once()
        note = sw.status()['structures']['600664']
        self.assertIn('箱顶 5.34', note)
        self.assertIn('收盘未站稳', note)

    def test_structure_without_signal_and_stale_quote(self):
        self.setup_hayao()
        self.q.update(open=5.30, high=5.31, price=5.25, low=5.20)
        scheduler.run_sell_alert('intraday')
        self.mail.assert_not_called()
        note = sw.status()['structures']['600664']
        self.assertIn('假阴真阳', note)
        self.assertIn('暂越', note)
        self.assertNotIn('箱顶', note)  # 不足默认40日
        self.assertNotIn('高承接', note)
        self.q.update(quote_time='20261214150000')
        sw.scan()
        self.assertFalse(sw.status()['structures'])

    def test_structure_support_recovery_and_configured_box(self):
        self.setup_hayao()
        self.cfg.strategy_rules.box_days = 20
        self.hist.return_value.loc[28, ['high', 'low']] = [5.16, 4.84]
        self.hist.return_value.loc[29:32, ['low', 'close', 'high']] = 5.21
        self.q.update(open=5.20, high=5.30, price=5.26, low=5.16, quote_time='20261215150000')
        self.clock.now.return_value = datetime(2026, 12, 15, 15, 5)
        for low, label in [(5.00, '回踩未破'), (4.99, '跌破后收回')]:
            self.q['low'] = low
            self.assertFalse(sw.scan('close')['signals'])
            note = sw.status()['structures']['600664']
            self.assertIn('高承接', note)
            self.assertIn('收盘突破', note)
            self.assertIn(label, note)
            self.assertIn('涨停日高低价中点 5 ', note)
        self.cfg.strategy_rules.box_max_range = .05
        sw.scan('close')
        self.assertNotIn('箱顶', sw.status()['structures']['600664'])

    def test_pullback_uses_latest_sealed_midpoint_and_checks_all_lows(self):
        d = pd.DataFrame(dict(close=[10.] * 45, high=10., low=9.9, volume=100.,
                              ma5=10., ma10=10., pct_change=0., limit_up=False))
        d.loc[40, 'limit_up'] = True
        d.loc[41, ['close', 'high', 'low', 'volume', 'pct_change', 'limit_up']] = [11., 11.04, 10.80, 500., 10., True]
        d.loc[42:44, ['close', 'high', 'low']] = [[11.4,11.5,10.95], [11.2,11.4,10.93], [11.3,11.4,10.92]]
        def scan():
            return mainwave._strategy_limitup_pullback(d, {})
        self.assertEqual(scan()['stage'], 'watch')
        d.loc[44, 'volume'] = 300.
        self.assertEqual(scan()['stage'], 'trigger')
        self.assertEqual(scan()['defense'], 10.92)
        d.loc[41, 'low'] = 10.81
        self.assertFalse(scan()['hit'])  # 中点 10.925，10.92 已跌破
        d.loc[44, 'low'] = 10.93
        self.assertEqual(scan()['defense'], 10.925)
        d.loc[41, 'low'] = 10.80
        d.loc[43, 'low'] = 10.91
        self.assertFalse(scan()['hit'])  # 盘中破中点后收回也不算
        d.loc[42:44, 'low'] = [11.3, 11.28, 11.27]
        d.loc[43, 'close'] = 11.3
        self.assertFalse(scan()['hit'])  # 一直远离支撑

    def test_strong_continue_rejects_intraday_break_of_limit_day_midpoint(self):
        d = pd.DataFrame(dict(close=[10.] * 50, high=10., low=10., volume=100.,
                              ma10=10., pct_change=0., limit_up=False))
        d.loc[46, ['close', 'high', 'low', 'volume', 'pct_change', 'limit_up']] = [11., 11., 9., 500., 10., True]
        d.loc[47:49, ['close', 'high', 'low']] = [[10.4, 10.5, 10.2], [10.4, 10.5, 10.1], [10.5, 10.6, 10.05]]
        self.patch(mainwave, '_volume_ratio_at', side_effect=[2., .5, 2., .5])
        result = mainwave._strategy_strong_continue(d, {})
        self.assertTrue(result['hit'])
        self.assertEqual(result['defense'], 10.)
        d.loc[48, 'low'] = 9.99
        self.assertFalse(mainwave._strategy_strong_continue(d, {})['hit'])

    def test_mixed_notification_marks_only_upgraded_rows(self):
        self.cfg.holdings.append('600002')
        self.spot.return_value['600002'] = dict(self.q, price=9.5)
        scheduler.run_sell_alert('intraday', price_only=True)
        title, body, rows = self.mail.call_args.args[1:]
        self.assertEqual([r['stage_label'] for r in rows], ['预警·日内下跌', '风险升级·日内下跌'])
        self.assertEqual(self.notice.call_args.args[2], rows)
        self.assertIn('风险升级·日内下跌', scheduler.notifier.build_email_html(title, body, rows))

    def test_positive_pullback_preview_and_upgrade(self):
        # high=10.6（非触板，涨停价 11.0）：普通冲高回落仍走预警/升级路径；
        # 触板回落场景见 20261216_limit_protection 回归。
        self.q.update(high=10.6, price=10.27, open=10.4)
        self.assertEqual(sw.scan(preview=True)['signals'][0]['strategy'], '冲高回落')
        self.assertFalse(sw.state.sent_keys)
        scheduler.run_sell_alert('intraday')
        self.assertIn('10.60', self.mail.call_args.args[2])
        self.assertEqual(len(sw.latest()), 1)
        self.q['price'] = 10.05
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
