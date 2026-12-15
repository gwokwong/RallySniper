"""涨停保护回归（2026-12-16，v2.0.28）：不希望错过贝岭式涨停。

背景：上海贝岭 600171 主升浪复盘发现两条误杀通道——
  1) 12-04 二板（首封 09:37）后 12-08 盘中杀到 20.26 跌破涨停日中点 20.73、
     收盘收回 22.83，「涨停日中点跌破」发出预警把用户在洗盘段吓出局（12-15 涨停）；
  2) 触及涨停价后炸板回落，只要回落 3% 即发「冲高回落·风险升级」，
     而冲板→炸板震荡→再回封正是主升浪常态。
修复：触板回落仍红盘 → 观察级；中点跌破已收回 → 观察级；14:45 复核/翻绿纪律不变。
"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, scheduler, sellwatch as sw


class LimitProtection(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(holdings=['600001'], notification=[config.NotifierConfig(enabled=True)])
        self.patch(config, '_config', self.cfg)
        self.patch(sw, 'state', sw.SellState())
        self.patch(ds, 'cache', ds.TTLCache())
        self.clock = self.patch(ds, 'datetime', wraps=datetime)
        self.clock.now.return_value = datetime(2026, 12, 16, 10, 1, 5)
        self.q = dict(name='测试', pre_close=10., price=10.67, high=11., low=9.98,
                      open=10.2, volume_ratio=1.5, quote_time='20261216100100')
        self.spot = self.patch(ds, 'spot_quote_map', return_value={'600001': self.q})
        self.hist = self.patch(ds, 'stock_history', return_value=None)
        self.patch(ds, 'stock_code_names', return_value={})
        self.patch(scheduler.signalstore, 'record_batch')
        self.notice = self.patch(scheduler.notifications, 'add')
        self.mail = self.patch(scheduler.notifier, 'broadcast', return_value=[{'success': True}])

    # ---- 触板回落：红盘观察、翻绿预警 ----

    def test_touched_limit_pullback_while_positive_is_observation(self):
        """触涨停板后回落 3.3%、仍红盘 → 观察级，不发卖出推送。"""
        result = scheduler.run_sell_alert('intraday', price_only=True)
        signals = [s for s in result['signals'] if s['strategy'] == '触板回落观察']
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]['level'], '观察')
        self.assertIn('涨停价 11.00', signals[0]['reasons'][0])
        self.assertIn('触板回落观察', result['title'])  # 走【持仓观察】通道
        self.assertNotIn('卖出', result['title'])
        self.assertFalse(sw.scan('confirm')['signals'])

    def test_touched_limit_turn_negative_keeps_warning(self):
        """触板后翻绿 → 冲高回落预警保留并注明触板。"""
        self.q.update(price=9.9, low=9.85, change_pct=-1.0)
        result = scheduler.run_sell_alert('intraday', price_only=True)
        rows = result['signals']
        strategies = {s['strategy'] for s in rows}
        self.assertIn('冲高回落', strategies)
        self.assertIn('卖出', result['title'])
        reason = next(s['reasons'][0] for s in rows if s['strategy'] == '冲高回落')
        self.assertIn('触涨停板', reason)
        self.assertIn('回落', reason)

    def test_not_touched_limit_pullback_still_warns(self):
        """未触板的高位回落不受豁免影响。"""
        self.q.update(high=10.6, price=10.2)
        result = scheduler.run_sell_alert('intraday', price_only=True)
        strategies = [s['strategy'] for s in result['signals']]
        self.assertIn('冲高回落', strategies)
        self.assertNotIn('触板回落观察', strategies)

    # ---- 涨停日中点跌破：收回降观察、复核纪律不变 ----

    def setup_midpoint(self):
        """24 平日(10) + 涨停日 12-15(10→11)；涨停日中点 (10+11)/2=10.5。

        hist 最后一根=涨停日，今日 12-16 盘中 pre_close=11.0。
        直接 mock _completed_history 绕过交易日校验（与 20261130_realtime 同法）。
        """
        close = pd.Series([10.] * 24)
        hist = pd.DataFrame(dict(
            date=pd.bdate_range(end='2026-12-12', periods=len(close)).strftime('%Y-%m-%d'),
            close=close, high=close, low=close * 0.99, volume=100., pct_change=0.))
        hist.loc[24] = dict(date='2026-12-15', close=11., high=11., low=10.,
                            volume=500., pct_change=10.0)
        real = sw._completed_history
        sw._completed_history = lambda c: hist  # type: ignore[assignment]
        self.addCleanup(setattr, sw, '_completed_history', real)
        self.cfg.holdings = ['600001']
        self.q.update(pre_close=11.0, quote_time='20261216100100')
        return 10.5  # 涨停日中点

    def test_midpoint_break_recovered_is_observation(self):
        """盘中跌破中点后收回 → 观察级；14:45 复核仍破 → 确认不变。"""
        mid = self.setup_midpoint()
        self.q.update(low=round(mid - 0.2, 2), price=round(mid + 0.3, 2),
                      high=round(mid + 0.5, 2), open=round(mid + 0.4, 2),
                      change_pct=-1.82)
        result = scheduler.run_sell_alert('intraday')
        rows = [s for s in result['signals'] if s['strategy'] == '涨停日中点跌破']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['level'], '观察')
        self.assertIn('跌破后收回', rows[0]['reasons'][0])
        self.assertIn('洗盘', ''.join(rows[0]['reasons']))
        # 14:45 复核：仍在下方 → 确认
        self.clock.now.return_value = datetime(2026, 12, 16, 14, 45)
        self.q.update(quote_time='20261216144500', price=round(mid - 0.3, 2),
                      low=round(mid - 0.3, 2), change_pct=-7.27)
        limit_rows = sw.scan('limit')['signals']
        self.assertTrue(any(s['level'] == '确认' for s in limit_rows))

    def test_midpoint_break_still_below_intraday_keeps_warning(self):
        """盘中跌破中点且未收回 → 预警不变。"""
        mid = self.setup_midpoint()
        self.q.update(low=round(mid - 0.2, 2), price=round(mid - 0.1, 2),
                      high=round(mid + 0.1, 2), open=round(mid + 0.2, 2),
                      volume_ratio=1.5, change_pct=-5.41)
        rows = [s for s in sw.scan()['signals'] if s['strategy'] == '涨停日中点跌破']
        self.assertTrue(any(s['level'] == '预警' for s in rows))


if __name__ == '__main__':
    unittest.main()
