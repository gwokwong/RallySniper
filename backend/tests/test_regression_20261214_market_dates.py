"""全市场机会的交易日、扫描快照和盘中报价。离线运行，不启动调度器。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, main, market_scan as ms


class MarketDateTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(ms, 'state', ms.MarketScanState()))
        self.stack.enter_context(patch.object(ds, 'cache', ds.TTLCache()))
        self.cfg = config.AppConfig()
        self.stack.enter_context(patch.object(ms, 'effective_config', return_value=self.cfg))
        self.old = {'date': '2026-12-10', 'code': '000668', 'price': 14.22, 'change_pct': 9.98}
        self.saved = {'snapshot': {'scan_date': '20261210'}, 'signals': [self.old]}
        self.stack.enter_context(patch.object(ms, 'last_scan_persisted', return_value=self.saved))

    def test_afternoon_unaccepted_limitup_is_not_a_recommendation(self):
        bad = {
            'quote_time': '20261214140100', 'price': 10.82, 'high': 11.00, 'pre_close': 10.00,
        }
        self.assertTrue(ms.afternoon_unaccepted_breakout('000668', bad))

        for quote in (
            {**bad, 'quote_time': '20261214125900'},
            {**bad, 'price': 10.95},
            {**bad, 'high': 10.90},
        ):
            self.assertFalse(ms.afternoon_unaccepted_breakout('000668', quote))

    def test_afternoon_unaccepted_breakout_is_removed_after_strategy_hit(self):
        hist = pd.DataFrame({
            'date': pd.bdate_range(end='2026-12-14', periods=40),
            'open': 10.0, 'high': 10.0, 'low': 9.8, 'close': 10.0,
            'volume': 100.0, 'pct_change': 0.0,
        })
        quote = {'quote_time': '20261214140100', 'price': 10.82, 'high': 11.0, 'pre_close': 10.0}
        metrics = {'name': '测试', 'volume_ratio': 1.0, 'turnover': 4.0,
                   'net_inflow': 0.0, 'inflow': 0.0, 'outflow': 0.0}
        with patch.object(ds, 'stock_history', return_value=hist), \
             patch.object(ms.mainwave, 'scan_indicators', return_value=hist), \
             patch.object(ms.mainwave, '_strategy_wash_reversal', return_value={
                 'hit': True, 'stage': 'trigger', 'reasons': ['测试命中'], 'strength': 1,
             }), \
             patch.object(ds, 'enrich_market_metrics', return_value=metrics):
            self.assertEqual(ms._scan_one(
                '000668', '测试', {}, {}, {'000668': '测试'},
                {'涨停回调': False, '强势续攻': False, '洗盘反包': True},
                {'rank_sort_enabled': False}, None, quote,
            ), [])

    def test_monday_without_index_bar_and_preopen_cache(self):
        with patch.object(ds, 'find_function', return_value=(lambda **kw: pd.DataFrame(
                {'date': ['2026-12-10', '2026-12-11']}), 'index')), patch.object(ds, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 14, 9, 29)
            self.assertEqual(ds.effective_trading_date()['date'], '20261211')
            clock.now.return_value = datetime(2026, 12, 14, 9, 30)
            self.assertEqual(ds.effective_trading_date()['date'], '20261214')
            self.assertEqual(ds.effective_trading_date(datetime(2026, 12, 13, 12))['date'], '20261211')

    def test_screen_calendar_distinguishes_session_scan_and_last_close(self):
        with patch.object(ds, 'datetime', wraps=datetime) as clock:
            for now, scan, closed in [(datetime(2026, 12, 14, 9, 25), '20261211', '20261211'),
                                      (datetime(2026, 12, 14, 10), '20261214', '20261211'),
                                      (datetime(2026, 12, 14, 15, 20), '20261214', '20261214'),
                                      (datetime(2026, 12, 13, 10), '20261211', '20261211')]:
                clock.now.return_value = now
                status = main.market_status()['data']
                self.assertEqual((status['scan_date'], status['close_date']), (scan, closed))
                if scan == '20261214':
                    self.assertEqual(status['previous_date'], '20261211')
            clock.now.return_value = datetime(2026, 10, 1, 10)
            self.assertEqual(main.market_status()['data']['status'], 'closed')

    def test_index_rejects_stale_source_and_rechecks_after_close(self):
        def index(day):
            return pd.DataFrame({'date': pd.bdate_range(end=day, periods=30), 'close': range(30)})
        with patch.object(ds, 'effective_trading_date', return_value=MONDAY) as dates, \
             patch.object(ds, 'find_function', return_value=(None, 'index')), \
             patch.object(ds, '_safe_call', side_effect=[index('2026-12-10'), index('2026-12-11')] * 3):
            self.assertEqual(ds.market_regime()['date'], '2026-12-11')
            dates.return_value = dict(MONDAY, market_status='after_hours')
            self.assertTrue(ds.market_regime()['degraded'])

    def test_screen_pending_and_config(self):
        self.cfg.strategies.洗盘反包 = True
        self.cfg.strategies.涨停回调 = self.cfg.strategies.强势续攻 = False
        with patch.object(ds, 'effective_trading_date', return_value=MONDAY):
            data = main.market_signals()['data']
            self.assertEqual(data['snapshot']['outcome'], 'pending')
            self.assertEqual(data['strategies'], ['洗盘反包'])
            self.assertEqual(data['snapshot']['scanned'], 0)

    def test_screen_does_not_use_thursday_as_friday_gate(self):
        from app import replay
        self.cfg.market_regime.ignition_enabled = True
        self.cfg.market_regime.ignition_bomb_gate_enabled = True
        self.cfg.market_regime.momentum_dead_zone_enabled = True
        for obj, key, value in [(ds, 'effective_trading_date', MONDAY), (ds, 'market_regime', {'bull': True}),
                (ds, 'ignition_premium', {'median': 4., 'n': 20}), (ds, 'limit_up_pool_detail', [{}] * 100),
                (ds, 'limit_up_pool_codes', ([], {}, {})), (replay, 'trading_dates', ['2026-12-10']),
                (replay, 'market_sentiment', {'2026-12-10': {'bomb_rate': 80}}),
                (replay, 'market_momentum', {'2026-12-10': -2})]:
            self.stack.enter_context(patch.object(obj, key, return_value=value))
        result = ms.scan_market()
        self.assertFalse(result.get('paused_by_ignition'))
        snap = main.market_signals()['data']['snapshot']
        self.assertEqual(snap['outcome'], 'failed')
        self.assertIn('炸板率', snap['warnings'])
        self.assertIn('动量', snap['warnings'])

    def test_missing_breadth_is_unknown_and_does_not_claim_zero(self):
        self.cfg.market_regime.ignition_bomb_gate_enabled = False
        self.cfg.market_regime.momentum_dead_zone_enabled = False
        self.cfg.market_regime.ignition_min_breadth = 60
        with patch.object(ds, 'effective_trading_date', return_value=MONDAY), \
             patch.object(ds, 'market_regime', return_value={'bull': True}), \
             patch.object(ds, 'ignition_premium', return_value={'median': 4., 'n': 20}), \
             patch.object(ds, 'limit_up_pool_detail', return_value=[]), \
             patch.object(main.replay, 'market_sentiment', return_value={}), \
             patch.object(ds, 'limit_up_pool_codes') as scan:
            ms.scan_market()
            snap = main.market_signals()['data']['snapshot']
            self.assertEqual(snap['outcome'], 'paused')
            self.assertIsNone(snap['ignition']['today_zt'])
            self.assertIn('广度数据缺失', snap['note'])
            scan.assert_not_called()

    def test_history_cache_separates_preopen_session_and_close(self):
        calls = []
        def history(symbol, period, start_date, end_date):
            calls.append(end_date)
            return pd.DataFrame(dict(date=pd.bdate_range(end=end_date, periods=45), open=10.,
                                     high=10., low=10., close=10., volume=100.))
        with patch.object(ds, 'find_function', return_value=(history, 'test')), \
             patch.object(ds, 'datetime', wraps=datetime) as clock:
            for hour in (9, 10, 11, 15):
                clock.now.return_value = datetime(2026, 12, 14, hour, 10)
                self.assertIsNotNone(ds.stock_history('000668'))
        self.assertEqual(calls, ['20261211', '20261214', '20261214'])

    def test_replace_partial_bar_and_keep_closed_day(self):
        hist = pd.DataFrame({'date': ['2026-12-11', '2026-12-14'], 'close': [13.92, 13.75]})
        hist.attrs['source'] = 'em'
        quote = dict(price=13.48, pre_close=13.92, open=13.9, high=14.1, low=13.45,
                     volume=181118., turnover=6.4, amount=247090000., quote_time='20261214103706')
        updated = ds.scan_bars(hist, MONDAY, quote)
        self.assertEqual(len(updated), 2)
        self.assertEqual(updated.iloc[-1]['volume'], 181118.)
        self.assertEqual(round(updated.iloc[-1]['pct_change'], 2), -3.16)
        self.assertEqual(hist.iloc[-1]['close'], 13.75)
        closed = dict(MONDAY, market_status='closed', is_closed=True)
        self.assertIs(ds.scan_bars(hist, closed, {}), hist)
        self.assertIsNone(ds.scan_bars(hist.iloc[:-1], closed, {}))

    def test_snapshot_never_revives_old_hits(self):
        with patch.object(ds, 'effective_trading_date', return_value=MONDAY):
            self.assertEqual(main.market_signals()['data']['signals'], [])
            self.saved['snapshot']['scan_date'] = '20261214'
            self.saved['signals'].append({'date': '2026-12-14', 'code': '600001'})
            data = main.market_signals()['data']
            self.assertEqual([x['code'] for x in data['signals']], ['600001'])
            self.assertEqual(data['snapshot']['signal_count'], 1)
            ms.state.scan_date = '20261214'
            ms.state.last_scan = '2026-12-14T10:00:00'
            self.assertEqual(main.market_signals()['data']['signals'], [])

    def test_gate_clears_previous_scan_and_records_date(self):
        ms.state.signals = [self.old]
        ms.state.scan_date = '20261210'
        ms.state.candidates = 200
        self.cfg.market_regime.ignition_enabled = True
        with patch.object(ds, 'effective_trading_date', return_value=MONDAY), \
             patch.object(ds, 'market_regime', return_value={'bull': True}), \
             patch.object(ds, 'ignition_premium', return_value={'median': -1.0}):
            result = ms.scan_market()
            self.assertTrue(result['paused_by_ignition'])
            self.assertEqual(result['scan_date'], '20261214')
            data = main.market_signals()['data']
            self.assertEqual(data['signals'], [])
            self.assertEqual(data['snapshot']['candidates'], 0)
            self.assertIn('未点火', data['snapshot']['note'])

    def test_scan_recomputes_wash_from_monday_quote(self):
        dates = pd.bdate_range(end='2026-12-11', periods=60).strftime('%Y-%m-%d')
        hist = pd.DataFrame(dict(date=dates, open=10., high=10., low=10., close=10.,
                                 volume=10000., turnover=2., amount=100000., pct_change=0.))
        hist.attrs['source'] = 'tx'
        hist.loc[56, ['close', 'pct_change']] = [9., -10.]
        hist.loc[58, ['high', 'close', 'pct_change']] = [11., 11., 10.]
        quote = dict(price=11., high=11., open=10., low=10., volume=200., amount=210000.,
                     turnover=3., pre_close=10., quote_time='20261214101754', source='tencent')
        self.cfg.market_regime.ignition_enabled = self.cfg.fundamental_filter.enabled = False
        self.cfg.strategies.涨停回调 = self.cfg.strategies.强势续攻 = False
        self.cfg.strategies.洗盘反包 = True
        self.cfg.market_filter.max_price = 20.
        self.cfg.market_filter.a_kill_skip_enabled = self.cfg.market_filter.vp_combo_filter_enabled = False
        for obj, name, value in [(ds, 'effective_trading_date', MONDAY), (ds, 'market_regime', {'bull': True}),
                (ds, 'limit_up_pool_codes', (['000668'], {}, {'000668': 100.})), (ds, 'stock_code_names', {}),
                (ds, 'fund_flow_map', {}), (ms.tdxwatch, 'latest_signals', {}), (ds, 'spot_quote_map', {'000668': quote})]:
            self.stack.enter_context(patch.object(obj, name, return_value=value))
        with patch.object(ds, 'datetime', wraps=datetime) as clock, \
             patch.object(ds, 'stock_history', return_value=hist) as history:
            clock.now.return_value = datetime(2026, 12, 14, 10, 18)
            rows = ms.scan_market()['signals']
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(main.market_signals()['data']['signals']), 1)
            self.cfg.market_filter.max_price = 9.
            stale = main.market_signals()['data']
            self.assertEqual(stale['signals'], [])
            self.assertEqual(stale['snapshot']['outcome'], 'pending')
            self.assertIn('配置', stale['snapshot']['note'])
            self.cfg.market_filter.max_price = 20.
            self.assertEqual([rows[0][k] for k in ('date', 'price', 'change_pct', 'volume_ratio', 'turnover')],
                             ['2026-12-14', 11., 10., 2., 3.])
            self.assertEqual(len(hist), 60)
            quote.update(price=10.99)
            self.assertEqual(ms.scan_market()['signals'], [])  # 差一分钱，不能算封板
            quote.update(price=10.1)
            self.assertEqual(ms.scan_market()['signals'], [])
            history.return_value = hist.iloc[:-1]  # 周四涨停，漏掉周五，不能拼接到周一
            quote.update(price=11.)
            self.assertFalse(ms.scan_market()['success'])
            self.assertEqual(ms.state.signals, [])
            history.return_value = hist
            quote.update(quote_time='20261210150000')
            self.assertFalse(ms.scan_market()['success'])
            self.assertIn('缺少有效行情', ms.state.note)


MONDAY = {'date': '20261214', 'previous_date': '20261211', 'label': '2026-12-14 周一',
          'market_label': '交易中', 'market_status': 'trading', 'is_closed': False}

if __name__ == '__main__':
    unittest.main()
