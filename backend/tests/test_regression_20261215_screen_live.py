"""大屏盘中扫描与收盘情绪补算，离线行情，不发通知。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, intraday_wzq, main, market_scan as ms, replay, sentimentwatch as mood


class ScreenLive(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.mock = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.eff = dict(date='20261215', previous_date='20261214', market_status='trading',
                        label='12-15', market_label='交易中', is_closed=False)
        self.mock(ds, 'effective_trading_date', return_value=self.eff)
        self.clock = self.mock(ds, 'datetime', wraps=datetime)
        self.clock.now.return_value = datetime(2026, 12, 15, 10, 18)
        self.mock(ms, 'datetime', wraps=datetime).now.return_value = self.clock.now.return_value
        self.mock(mood, '_last', {'date': '2026-12-11', 'factors': {}})
        self.mock(mood.scanstore, 'load', return_value=None)
        self.mock(mood.scanstore, 'save')
        self.mock(mood.notifier, 'broadcast')
        self.mock(replay, 'cache_status', return_value={'end_date': '2026-12-14'})
        self.cfg = config.AppConfig(run_mode='monster')
        self.cfg.strategies.洗盘反包 = True
        self.cfg.strategies.强势续攻 = self.cfg.strategies.涨停回调 = False
        self.cfg.market_filter.max_price = 20
        self.cfg.market_filter.cyb = self.cfg.market_filter.include_st = False
        self.cfg.market_filter.turnover_max = 8
        self.cfg.market_filter.vp_combo_filter_enabled = False
        self.cfg.fundamental_filter.enabled = False
        self.mock(config, '_config', self.cfg)
        self.mock(ms, 'state', ms.MarketScanState())
        self.mock(ms, 'screen_state', ms.MarketScanState())
        self.mock(ds, 'market_regime', return_value={'bull': True})
        self.mock(ds, 'fund_flow_map', return_value={})
        self.mock(ms.tdxwatch, 'latest_signals', return_value={})
        self.mock(ds, 'limit_up_pool_codes', return_value=([], {}, {}))
        self.names = {'600001': '样本', '300001': '创业板', '600002': 'ST样本', '600003': '高价', '600004': '高换手'}
        self.mock(ds, 'stock_code_names', return_value=self.names)
        q = dict(price=10.6, high=10.6, open=10., low=10., volume=200., amount=210000.,
                 turnover=3., pre_close=10., quote_time='20261215101754', source='tencent')
        self.quotes = {c: dict(q, name=n) for c, n in self.names.items()}
        self.quotes['600003'].update(price=33., high=33., pre_close=30.)
        self.quotes['600004']['turnover'] = 9.
        self.spot = self.mock(ds, 'spot_quote_map', side_effect=lambda codes: {c:self.quotes[c] for c in codes})
        self.bars = pd.DataFrame(dict(date=pd.bdate_range(end='2026-12-14', periods=60).strftime('%Y-%m-%d'),
                                      open=10., high=10., low=10., close=10., volume=10000., pct_change=0.))
        self.bars.loc[56, ['close', 'pct_change']] = [9., -10.]
        self.mock(ds, 'stock_history', return_value=self.bars)

    def test_pending_daily_bars_do_not_relabel_old_sentiment(self):
        replay.cache_status.return_value['end_date'] = '2026-12-11'
        build = self.mock(mood, 'build_panel')
        panel = mood.latest()
        self.assertEqual(panel['date'], '2026-12-11')
        self.assertIn('2026-12-14', panel['error'])
        build.assert_not_called()

    def test_recover_last_close_without_intraday_premium_or_mail(self):
        self.bars.loc[58, ['close', 'high', 'pct_change']] = [11., 11., 10.]
        self.bars.loc[59, 'pct_change'] = -2.
        self.mock(replay, '_load_bars', return_value={'600001': self.bars})
        self.mock(replay, 'market_momentum', return_value={})
        self.mock(replay, 'market_sentiment', return_value={})
        self.mock(ds, 'ignition_premium', side_effect=AssertionError('不能套用今日行情'))
        panel = mood.latest()
        self.assertEqual(panel['date'], '2026-12-14')
        self.assertEqual(panel['factors']['premium'], -2.)
        mood.notifier.broadcast.assert_not_called()
        self.assertEqual(mood.latest(), panel)
        replay._load_bars.assert_called_once()

    def test_screen_only_preview_is_filtered_and_keeps_scheduled_scan_free(self):
        ms.state.running = True
        result = ms.scan_market(screen=True)
        self.assertTrue(result['success'])
        self.assertTrue(ms.state.running)
        self.assertFalse(ms.state.signals)
        data = main.market_signals(screen=True)['data']
        self.assertEqual(data['interval_seconds'], 300)
        self.assertEqual([s['code'] for s in data['signals']], ['600001'])
        item = data['signals'][0]
        self.assertEqual((item['stage'], item['defense'], item['limit_price']), ('watch', 9., 11.))
        self.cfg.market_filter.max_price = 10.
        self.assertEqual(main.market_signals(screen=True)['data']['signals'], [])
        mood.notifier.broadcast.assert_not_called()
        mood.scanstore.save.assert_not_called()

    def test_sealed_is_trigger_but_marked_as_sealed(self):
        self.quotes['600001'].update(price=11., high=11.)
        item = ms.scan_market(screen=True)['signals'][0]
        self.assertEqual((item['stage'], item['sealed']), ('trigger', True))
        self.assertEqual(item['defense'], 9.)

    def test_off_hours_or_running_do_not_start_work(self):
        self.eff['market_status'] = 'lunch'
        self.assertFalse(ms.scan_market(screen=True)['success'])
        self.eff['market_status'] = 'trading'
        ms.screen_state.running = True
        self.assertFalse(ms.scan_market(screen=True)['success'])
        self.spot.assert_not_called()

    def test_existing_intraday_entries_obey_current_screen_limits(self):
        rows = [dict(q, code=c, volume_ratio=1., actionable=True, max_buy=25.)
                for c, q in self.quotes.items()]
        self.mock(intraday_wzq, 'status', return_value={'items': rows})
        items = main.intraday_wzq_status(screen=True)['data']['items']
        self.assertEqual([r['code'] for r in items if r['actionable']], ['600001'])
        self.assertEqual(items[0]['max_buy'], 20.)
        self.assertEqual(rows[0]['max_buy'], 25.)


if __name__ == '__main__':
    unittest.main()
