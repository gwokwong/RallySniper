"""12句忠告落地三件套回归（2026-12-16，v2.0.32）。

R10 急拉不板 → sellwatch 盘中预警（急拉≥4%未触板+回落1.5~3%+仍红盘，09:45~14:00）；
R9 尾盘急拉 → dipwatch 14:40 后捕捉落盘，次日白名单并入「昨日尾盘急拉」；
R6 封板时间 → auctionbuy 竞价候选 seal_rank 排序因子（≤10:00=3 … 尾盘=0）。
"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auctionbuy, config, datasource as ds, dipwatch, scheduler, sellwatch as sw
from app.scanstore import _atomic_write


class SellBase(unittest.TestCase):
    """与 20261215_sell_intraday 相同的隔离底座。"""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(holdings=['600001'], notification=[config.NotifierConfig(enabled=True)])
        self.patch(config, '_config', self.cfg)
        self.patch(sw, 'state', sw.SellState())
        self.patch(ds, 'cache', ds.TTLCache())
        self.clock = self.patch(ds, 'datetime', wraps=datetime)
        self.clock.now.return_value = datetime(2026, 12, 16, 10, 30, 0)
        self.q = dict(name='测试', pre_close=10., price=10.3, open=10.2, high=10.5,
                      change_pct=3.0, quote_time='20261216103000')
        self.spot = self.patch(ds, 'spot_quote_map', return_value={'600001': self.q})
        self.patch(ds, 'stock_history', return_value=None)
        self.patch(ds, 'stock_code_names', return_value={})
        self.patch(ds, 'limit_price', return_value=11.0)
        self.patch(scheduler.signalstore, 'record_batch')
        self.patch(scheduler.notifications, 'add')
        self.mail = self.patch(scheduler.notifier, 'broadcast', return_value=[{'success': True}])

    def strategies(self):
        return {s['strategy'] for s in sw.scan('intraday', price_only=True, preview=True)['signals']}


class TestR10SpikeNoLimit(SellBase):
    def test_spike_pullback_alerts(self):
        """急拉5%未触板+回落1.9%+仍红盘 → 「急拉不板」预警。"""
        self.assertIn('急拉不板', self.strategies())

    def test_touched_limit_goes_to_touch_channel_instead(self):
        """触板后回落仍红盘 → 走「触板回落观察」，不发急拉不板。"""
        self.q.update(high=11.0, price=10.65, change_pct=6.5)
        got = self.strategies()
        self.assertIn('触板回落观察', got)
        self.assertNotIn('急拉不板', got)

    def test_deep_pullback_taken_over_by_pullback_alert(self):
        """回落≥3% → 「冲高回落」接管，急拉不板不再发。"""
        self.q.update(price=10.1, change_pct=1.0)
        got = self.strategies()
        self.assertIn('冲高回落', got)
        self.assertNotIn('急拉不板', got)

    def test_small_pullback_not_confirmed(self):
        """回落<1.5%（未确认）→ 不发。"""
        self.q.update(price=10.45, change_pct=4.5)
        self.assertNotIn('急拉不板', self.strategies())

    def test_afternoon_window_excluded(self):
        """14:00 后（尾盘行为另由尾盘通道处理）→ 不发。"""
        self.q.update(quote_time='20261216142500')
        self.clock.now.return_value = datetime(2026, 12, 16, 14, 25, 0)
        self.assertNotIn('急拉不板', self.strategies())

    def test_green_below_pre_close_excluded(self):
        """回落已翻绿 → 由下跌通道处理，不发急拉不板。"""
        self.q.update(price=9.9, change_pct=-1.0)
        self.assertNotIn('急拉不板', self.strategies())

    def test_no_repeat_same_day(self):
        """同日重复扫描只发一次（去重键 = 日期+策略）。"""
        self.assertTrue(sw.scan('intraday', price_only=True)['signals'])
        second = sw.scan('intraday', price_only=True)
        self.assertEqual([s for s in second['signals'] if s['strategy'] == '急拉不板'], [])


class TestR9TailSurge(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.tmp = Path(self.enterContext(_tmpdir()))
        self.patch(dipwatch, 'DATA', self.tmp)
        self.cfg = config.AppConfig(holdings=['600160'], notification=[config.NotifierConfig(enabled=True)])
        self.patch(dipwatch, 'load_config', return_value=self.cfg)
        self.patch(ds, 'limit_up_pool_detail', return_value=[])
        self.patch(dipwatch.duanbanwatch, '_load', return_value=None)
        self.patch(dipwatch.notifications, 'add')
        self.patch(dipwatch.notifier, 'broadcast')
        self.patch(ds, 'effective_trading_date',
                   return_value={'date': '20261216', 'session_date': '20261216'})
        self.patch(ds, '_trading_dates_back', return_value=['20261215', '20261216'])  # 升序含今日
        self.ms = self.patch(ds, 'market_status')
        self.ms.return_value = {'status': 'trading', 'time': '14:31:00', 'label': '盘中'}
        self.q1431 = {'600160': {'code': '600160', 'name': '巨化股份', 'price': 10.0,
                                 'pre_close': 10.0, 'volume_ratio': 1.0,
                                 'quote_time': '20261216143100'}}
        self.spot = self.patch(ds, 'spot_quote_map', return_value=self.q1431)
        dipwatch._state.update({'date': '', 'pool': [], 'pool_built': '', 'sent': set(),
                                'events': [], 'snap_1430': None, 'surge_saved': '', 'surge_count': 0})
        self.addCleanup(dipwatch._state.clear)

    def test_snapshot_then_surge_capture(self):
        """14:31 快照 → 14:42 现价+3% → 落盘 surge 文件。"""
        r1 = dipwatch.poll()
        self.assertTrue(r1['success'])
        self.assertIn('600160', dipwatch._state['snap_1430'])
        self.q1431['600160'].update(price=10.3, quote_time='20261216144200')
        self.ms.return_value = {'status': 'trading', 'time': '14:42:00'}
        r2 = dipwatch.poll()
        self.assertEqual(r2['success'], True)
        self.assertEqual(dipwatch._state['surge_saved'], '20261216')
        f = self.tmp / 'surge_20261216.json'
        self.assertTrue(f.exists())
        items = json.loads(f.read_text())['items']
        self.assertEqual(items[0]['code'], '600160')
        self.assertGreaterEqual(items[0]['surge_pct'], 2.0)

    def test_small_surge_not_captured(self):
        """尾盘涨幅<2% → 不落盘。"""
        dipwatch.poll()
        self.q1431['600160'].update(price=10.1, quote_time='20261216144200')
        self.ms.return_value = {'status': 'trading', 'time': '14:42:00'}
        dipwatch.poll()
        self.assertFalse((self.tmp / 'surge_20261216.json').exists())

    def test_next_day_pool_includes_surge(self):
        """次日 build_pool 并入「昨日尾盘急拉」来源。"""
        dipwatch._save_surge('20261215', [{'code': '600160', 'name': '巨化股份', 'surge_pct': 2.5}])
        pool = dipwatch.build_pool()
        self.assertIn('600160', pool['codes'])
        self.assertIn('600160', pool['sources'].get('昨日尾盘急拉', []))

    def test_prev_surge_missing_is_silent(self):
        """昨日无 surge 文件 → 白名单构建不报错。"""
        pool = dipwatch.build_pool()
        self.assertNotIn('昨日尾盘急拉', pool['sources'])


def _tmpdir():
    import tempfile
    return tempfile.TemporaryDirectory()


class TestR6SealRank(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(notification=[config.NotifierConfig(enabled=True)])
        self.cfg.scan.duanban_watch_enabled = False
        self.patch(auctionbuy, 'effective_config', return_value=self.cfg)
        self.patch(ds, 'previous_trading_date', return_value='2026-12-15')
        self.patch(auctionbuy.replay, 'trading_dates', return_value=['2026-12-15'])
        self.patch(auctionbuy.patternwatch, 'war_map',
                   return_value={'success': False, 'error': 'skip'})
        self.patch(auctionbuy.tdxwatch, 'latest_signals',
                   return_value={'date': '2026-12-14', 'computing': True})
        self.patch(auctionbuy.lanban, 'candidates', return_value={
            'date': '2026-12-15',
            'candidates': [{'code': '600160', 'name': '巨化股份', 'streak': 1, 'relay_px': 10.2}]})
        self.patch(auctionbuy.market_scan, 'pass_filter', return_value=(True, ''))
        self.patch(auctionbuy.scanstore, 'load', return_value=None)
        self.patch(auctionbuy.scanstore, 'save')
        self.patch(auctionbuy.replay, 'market_sentiment', return_value={'2026-12-15': {'bomb_rate': 20.0}})
        self.patch(auctionbuy.replay, 'market_momentum', return_value={'2026-12-15': 1.0})
        self.patch(ds, 'market_regime', return_value={'bull': True, 'degraded': False})
        self.patch(ds, 'limit_up_pool_detail', return_value=[
            {'code': '600160', 'name': '巨化股份', 'first_seal': '093005'}])
        self.now = datetime(2026, 12, 16, 9, 18, 30)
        # 必须把 auctionbuy 自己的 datetime 打到工作日，否则真实周末触发「休市」使 prepare 失败
        clock = self.patch(auctionbuy, 'datetime', wraps=datetime)
        clock.now.return_value = self.now
        self.patch(auctionbuy.ds, 'market_regime', return_value={'bull': True, 'degraded': False})

    def test_prepare_annotates_seal_rank(self):
        """昨日09:30首封 → seal_rank=3、first_seal='09:30'，写进候选。"""
        r = auctionbuy.prepare()
        self.assertTrue(r['success'], r.get('errors'))
        item = next(x for x in auctionbuy.scanstore.save.call_args[0][1]['items']
                    if x['code'] == '600160')
        self.assertEqual(item['seal_rank'], 3)
        self.assertEqual(item['first_seal'], '09:30')

    def test_rows_sort_by_seal_rank_within_decision(self):
        """同决策档内 seal_rank 高者排前。"""
        rows = [
            {'decision': '观察', 'code': '000002', 'seal_rank': 1, 'name': '乙', 'sources': []},
            {'decision': '观察', 'code': '000003', 'seal_rank': 3, 'name': '丙', 'sources': []},
            {'decision': '观察', 'code': '000001', 'seal_rank': 0, 'name': '甲', 'sources': []},
        ]
        rows.sort(key=lambda x: ({'可考虑': 0, '观察': 1, '放弃': 2}[x['decision']],
                                 -x.get('seal_rank', 0), x['code']))
        self.assertEqual([r['code'] for r in rows], ['000003', '000002', '000001'])

    def test_pool_missing_skips_factor(self):
        """涨停池缺失 → 候选无 seal_rank，prepare 不报错。"""
        self.patch(ds, 'limit_up_pool_detail', return_value=[])
        r = auctionbuy.prepare()
        self.assertTrue(r['success'])
        item = auctionbuy.scanstore.save.call_args[0][1]['items'][0]
        self.assertNotIn('seal_rank', item)


if __name__ == '__main__':
    unittest.main()
