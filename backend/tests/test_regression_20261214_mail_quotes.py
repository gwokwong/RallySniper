"""邮件行情链路离线回归，禁止实际投递或写入扫描记录。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auctionwatch, config, datasource as ds, etfwatch, mainwave, monitor, notifier
from app import patternwatch, scheduler, sentimentwatch, tdxwatch, wzqwatch, yesterday


class MailQuotes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.clock = self.stack.enter_context(patch.object(ds, 'datetime', wraps=datetime))
        self.clock.now.return_value = datetime(2026, 12, 14, 10, 37, 10)
        self.cfg = config.AppConfig(watchlist=['000668'], holdings=['000668'], holding_costs={'000668': 10.})
        self.cfg.notification = [config.NotifierConfig(id='test', enabled=True)]
        self.q = dict(price=14.85, pre_close=14.65, change_pct=9.98, high=16.12, low=14., open=14.7,
                      volume=200., amount=300000., quote_time='20261214103706')
        self.quotes = self.mock(ds, 'spot_quote_map', {'000668': self.q})
        self.stack.enter_context(patch.object(ds, 'cache', ds.TTLCache()))
        self.stack.enter_context(patch.object(monitor, 'state', monitor.MonitorState()))
        self.mock(scheduler, 'load_config', self.cfg)
        self.mock(mainwave, 'effective_config', self.cfg)
        self.mock(mainwave, '_spot_name_map', {'000668': '测试'})
        self.record = self.mock(monitor.signalstore, 'record_batch', None)
        self.mock(scheduler.notifications, 'add', {'id': 1})
        self.mail = self.mock(notifier, 'broadcast', [])
        self.mock(monitor, 'broadcast', [])

    def mock(self, obj, key, value):
        return self.stack.enter_context(patch.object(obj, key, return_value=value))

    def test_watchlist_recomputes_before_cooldown(self):
        hist = pd.DataFrame(dict(date=pd.bdate_range(end='2026-12-11', periods=40).strftime('%Y-%m-%d'),
                                 close=14.65, high=14.65, low=13., open=13., volume=100., pct_change=10.))
        self.mock(ds, 'stock_history', hist)
        def strategy(frame, rules):
            return dict(hit=frame.iloc[-1]['pct_change'] >= 9.9, reasons=['涨停'], stage='trigger')
        self.cfg.strategies.洗盘反包 = True
        with patch.object(mainwave, 'STRATEGIES', [('洗盘反包', strategy, '', 'up')]):
            for stamp in ['20261211150000', '', '20261214093500', '20261214103706']:
                self.q['quote_time'] = stamp
                self.assertEqual(monitor.scan_once(self.cfg)['signal_count'], 0)
            monitor.broadcast.assert_not_called()
            self.assertFalse(monitor.state._last_sent)
            self.assertFalse(any(c.args[0] for c in self.record.call_args_list))
            self.q['price'] = 16.12
            monitor.scan_once(self.cfg)
            row = monitor.broadcast.call_args.args[3][0]
            self.assertEqual((row['date'], row['price'], row['change_pct']), ('2026-12-14', 16.12, 10.03))
            self.assertIn('10:37:06', notifier.build_email_html('', '', [row]))

    def test_watchlist_wash_requires_exact_limit(self):
        hist = pd.DataFrame(dict(date=pd.bdate_range(end='2026-12-11', periods=60).strftime('%Y-%m-%d'),
                                 close=14.65, high=14.65, low=13., open=14., volume=100., pct_change=0.))
        hist.loc[56, ['close', 'pct_change']] = [13.2, -9.9]
        self.mock(ds, 'stock_history', hist)
        self.cfg.strategies.洗盘反包 = True
        wash = [row for row in mainwave.STRATEGIES if row[0] == '洗盘反包']
        with patch.object(mainwave, 'STRATEGIES', wash):
            self.q.update(price=16.11, high=16.12)
            self.assertEqual(monitor.scan_once(self.cfg)['signal_count'], 0)
            monitor.broadcast.assert_not_called()
            self.q.update(price=16.12)
            self.assertEqual(monitor.scan_once(self.cfg)['signal_count'], 1)
            self.assertEqual(monitor.broadcast.call_args.args[3][0]['change_pct'], 10.03)

    def test_auction_uses_matching_price_and_monday_session(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 9, 26)
        self.mock(auctionwatch, 'load_config', self.cfg)
        self.mock(auctionwatch, '_prev_state', {})
        self.cfg.etf.pool = []
        self.q.update(quote_time='20261211150000', price=14.65, open=15.)
        self.assertFalse(auctionwatch.auc_scan()['stocks'])
        self.mail.assert_not_called()
        self.q['quote_time'] = '20261214092503'
        result = auctionwatch.auc_scan()
        self.assertEqual(result['date'], '2026-12-14')
        self.assertEqual(result['stocks'][0]['gap'], 2.39)
        self.mail.assert_called_once()

    def test_etf_live_never_merges_undated_price_with_todays_open(self):
        self.mock(ds, 'etf_spot', [{'code': '000668', 'price': 12.}])
        self.mock(etfwatch, '_pool_codes', [('000668', '测试')])
        self.assertEqual(etfwatch.spot_map()['000668']['price'], 14.85)
        self.q['quote_time'] = '20261211150000'
        self.assertEqual(etfwatch.spot_map(), {})

    def test_close_requires_close_quote_and_previous_session_is_not_live(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 15, 10)
        self.q['quote_time'] = '20261214145959'
        self.assertEqual(ds.fresh_quote_map(['000668']), {})
        self.q['quote_time'] = '20261214150001'
        self.assertEqual(ds.fresh_quote_map(['000668'])['000668']['change_pct'], 1.37)
        self.clock.now.return_value = datetime(2026, 12, 14, 13, 0, 5)
        for t in ('20261214113000', '20261214130100', '20261214129900'):
            self.q['quote_time'] = t
            self.assertEqual(ds.fresh_quote_map(['000668']), {})

    def test_tdx_matches_stock_date_after_suspension(self):
        dates = pd.bdate_range(end='2026-12-14', periods=50).strftime('%Y-%m-%d').tolist()
        frame = pd.DataFrame(dict(date=dates[3:], close=10., pct_change=3.))
        self.mock(patternwatch.replay, 'trading_dates', dates)
        self.mock(patternwatch.replay, '_load_bars', {'000668': frame})
        self.mock(ds, 'stock_code_names', {})
        self.mock(tdxwatch, '_compute_signals', {'测试': [True] * len(frame)})
        self.assertEqual(tdxwatch.scan_day(dates[-1])[0]['pct'], 3.)

    def test_after_hours_watch_checks_date_before_empty_mail(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 15, 20)
        self.mock(wzqwatch, 'load_config', self.cfg)
        self.mock(ds, 'stock_code_names', {'000668': '测试'})
        self.q.update(quote_time='20261211150000', volume_ratio=3.)
        self.assertFalse(wzqwatch.run_watch()['success'])
        self.mail.assert_not_called()
        self.q.update(quote_time='20261214150000', high=15.22)
        self.assertTrue(wzqwatch.run_watch()['success'])
        self.mail.assert_called_once()
        self.assertIn('无巨量炸板', self.mail.call_args.args[1])

    def test_no_close_data_no_sentiment_mail(self):
        self.mock(sentimentwatch, 'load_config', self.cfg)
        self.mock(sentimentwatch.replay, '_load_bars', {})
        self.mock(sentimentwatch.replay, 'market_sentiment', {})
        self.mock(sentimentwatch.replay, 'market_momentum', {})
        self.mock(sentimentwatch.scanstore, 'save', None)
        self.mock(ds, 'ignition_premium', {})
        sentimentwatch.push()
        self.mail.assert_not_called()

    def test_scheduled_followup_uses_same_guard_as_manual(self):
        self.mock(ds, 'limit_up_pool_detail', [{'code': '000668', 'name': '测试'}])
        self.mock(scheduler.scanstore, 'claim_once', True)
        self.mock(yesterday.scanstore, 'save', None)
        self.q['quote_time'] = '20261211150000'
        scheduler._yesterday_job('10:37')
        self.mail.assert_not_called()
        self.q['quote_time'] = '20261214103706'
        scheduler._yesterday_job('10:37')
        _, title, body, rows = self.mail.call_args.args
        message = notifier._build_message(config.NotifierConfig(id='test', mail_from='test@example.invalid'),
                                          title, body, rows, ['user@example.invalid'])
        for part in message.iter_parts():
            self.assertIn('10:37:06', part.get_content())
            self.assertIn('+1.37%', part.get_content())

    def test_limit_price_is_not_strategy_threshold(self):
        q = dict(self.q, price=16.09, high=16.09, change_pct=9.83)
        self.assertNotIn(yesterday.classify('000668', '测试', {}, q)[0], ('连板', '炸板'))
        q['high'] = 16.12
        self.assertIn('16.12', yesterday.classify('000668', '测试', {}, q)[1])
        q.update(price=16.12, change_pct=10.03)
        self.assertEqual(yesterday.classify('000668', '测试', {}, q)[0], '连板')

    def test_html_distinguishes_missing_and_zero(self):
        html = notifier.build_email_html('', '', [{'change_pct': v} for v in (None, 0, float('nan'), '坏值')])
        self.assertEqual(html.count('+0.00%'), 1)
        self.assertNotIn('nan%', html)
        self.assertNotIn('>现价<', html)

    def test_lunch_uses_morning_close_not_profit(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 11, 35)
        self.q['quote_time'] = '20261214113000'
        self.q['name'] = '操作纪律'
        names = self.mock(ds, 'stock_code_names', {'000668': '测试股票'})
        self.mock(ds, 'ignition_premium', {})
        self.mock(ds, 'limit_up_pool_detail', [])
        self.mock(ds, 'industry_boards', None)
        self.mock(scheduler.sellwatch, 'position_plan', dict(success=True, pnl_pct=46.5, last_close=14.65,
                                                            last_date='2026-12-11', rules=['测试']))
        scheduler._lunch_review_job()
        body, rows = self.mail.call_args.args[2:]
        self.assertIn('46.50%', body)
        self.assertEqual([s['change_pct'] for s in rows], [1.37])
        self.assertEqual(rows[0]['name'], '测试股票')
        self.assertIn('测试股票(000668)', body)
        self.q['name'] = '行情名称'
        scheduler._lunch_review_job()
        self.assertEqual(self.mail.call_args.args[3][0]['name'], '行情名称')
        names.return_value = {}
        del self.q['name']
        scheduler._lunch_review_job()
        self.assertEqual(self.mail.call_args.args[3][0]['name'], '000668')
        self.q['quote_time'] = '20261214100000'
        scheduler._lunch_review_job()
        self.assertFalse(self.mail.call_args.args[3])
        self.assertIn('操作纪律', self.mail.call_args.args[2])

    def test_discipline_cards_never_become_quotes_in_either_mail_format(self):
        rows = [dict(strategy='操作纪律', name='000668', code='000668', stage_label='纪律卡', change_pct=46.5),
                dict(strategy='持仓', name='测试股票', code='000668', change_pct=1.37),
                dict(strategy='持仓', name='操作纪律', code='600001', change_pct=2.)]
        message = notifier._build_message(config.NotifierConfig(id='test', mail_from='test@example.invalid'),
                                          '午盘', '操作纪律正文', rows, ['user@example.invalid'])
        for part in message.iter_parts():
            text = part.get_content()
            self.assertIn('操作纪律正文', text)
            self.assertEqual(text.count('操作纪律'), 1)
            self.assertIn('测试股票', text)
            self.assertIn('+1.37%', text)
            self.assertIn('600001', text)
            self.assertNotIn('46.50%', text)

    def test_yesterday_missing_then_valid(self):
        self.mock(ds, 'limit_up_pool_detail', [{'code': '000668', 'name': '测试', 'streak': 1}])
        self.mock(yesterday.scanstore, 'save', None)
        self.q['quote_time'] = '20261211150000'
        self.assertFalse(scheduler.run_yesterday_push('10:37')['success'])
        self.mail.assert_not_called()
        self.q['quote_time'] = '20261214103706'
        self.assertTrue(scheduler.run_yesterday_push('10:37')['success'])
        self.assertEqual(self.mail.call_args.args[3][0]['change_pct'], 1.37)

    def test_preopen_map_uses_friday_and_rejects_thursday(self):
        self.clock.now.return_value = datetime(2026, 12, 14, 9, 25)
        dates = self.mock(patternwatch.replay, 'trading_dates', ['2026-12-10', '2026-12-11'])
        self.mock(patternwatch.replay, 'market_sentiment', {})
        self.mock(patternwatch, 'load_config', self.cfg)
        self.mock(patternwatch, '_prepare_day', None)
        self.mock(ds, 'stock_code_names', {})
        self.mock(ds, 'industry_map_full', {})
        self.stack.enter_context(patch.object(patternwatch, 'state', patternwatch.PatternState()))
        patternwatch.state.date = '20261211'
        patternwatch.state.alerted = {'000668:rev'}
        self.assertEqual(patternwatch.war_map()['prev_date'], '2026-12-11')
        self.assertFalse(patternwatch.state.alerted)
        dates.return_value = ['2026-12-10']
        self.assertFalse(patternwatch.war_map()['success'])


if __name__ == '__main__':
    unittest.main()
