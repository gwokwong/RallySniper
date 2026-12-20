"""尾盘/明日候选箱体上沿标记；离线，不发送通知。"""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import datasource as ds, tailpick


class TailpickBoxTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.stack.enter_context(patch.object(tailpick, 'STATE_DIR', self.root))
        self.bars = pd.DataFrame(dict(
            date=pd.bdate_range(end='2026-12-15', periods=20).strftime('%Y-%m-%d'),
            high=10., low=9., close=9.5))
        self.history = self.stack.enter_context(patch.object(ds, 'stock_history', return_value=self.bars))

    def mark(self, price, bars=None):
        self.history.return_value = self.bars if bars is None else bars
        stock = dict(code='600001', name='样本', price=price, pct=3.2, amount_yi=5.,
                     signal='技术补位', pool='technical')
        tailpick._mark_box_top([stock], '20261216', fetch=True)
        return stock

    def test_upper_edge_including_touch_is_marked_but_breakout_and_middle_are_not(self):
        for price in [9.7, 9.9, 10.]:
            with self.subTest(price=price):
                stock = self.mark(price)
                self.assertIn('箱体上沿·未突破', stock['box_top_note'])
                self.assertIn('箱顶 10.00 元', tailpick._stock_line(stock))
        for price in [9.69, 10.01]:
            self.assertNotIn('box_top_note', self.mark(price))

    def test_wide_range_trend_short_and_invalid_history_are_not_marked(self):
        variants = [self.bars.assign(low=8.), self.bars.assign(close=[9.]*10 + [9.9]*10),
                    self.bars.iloc[:-1], self.bars.assign(high=float('nan')),
                    self.bars.assign(high=float('inf'))]
        for bars in variants:
            with self.subTest(history=bars.shape):
                self.assertNotIn('box_top_note', self.mark(9.9, bars))

    def test_today_and_future_bars_do_not_move_box_top(self):
        bars = pd.concat([self.bars, pd.DataFrame([
            dict(date='2026-12-16', high=12., low=8., close=11.),
            dict(date='2026-12-17', high=15., low=7., close=14.)])], ignore_index=True)
        self.assertEqual(self.mark(9.9, bars)['box_top_note'], self.mark(9.9)['box_top_note'])

    def test_compose_marks_both_labels_without_filtering_or_reordering(self):
        stocks = [dict(code='600001', price=9.9, pool='strategy'),
                  dict(code='600002', price=10.1, pool='strategy')]
        for name, value in [('_blocked_buy_codes', set()), ('hot_board_codes', set()),
                            ('yesterday_zt_streaks', {}), ('strategy_candidates', stocks),
                            ('technical_candidates', []), ('_trading', False),
                            ('etf_advice', dict(buy=[], dip=[], review=[]))]:
            self.stack.enter_context(patch.object(tailpick, name, return_value=value))
        self.stack.enter_context(patch.object(ds, 'effective_trading_date', return_value=dict(date='20261216')))
        for label in ['尾盘', '明日候选']:
            result = tailpick.compose(label)
            self.assertEqual([s['code'] for s in result['stocks']], ['600001', '600002'])
            self.assertIn('box_top_note', result['stocks'][0])
            self.assertNotIn('box_top_note', result['stocks'][1])

    def test_saved_candidates_are_backfilled_on_read_without_fetch_or_rewrite(self):
        self.stack.enter_context(patch.object(tailpick, '_blocked_buy_codes', return_value=set()))
        (self.root / 'kline_cache').mkdir()
        self.bars.to_csv(self.root / 'kline_cache/600001.csv', index=False)
        saved = self.root / 'tailpick_2026-12-16.json'
        raw = json.dumps(dict(date='2026-12-16', stocks=[dict(code='600001', price=9.9)]))
        saved.write_text(raw)
        result = tailpick.latest('2026-12-16')
        self.assertIn('box_top_note', result['stocks'][0])
        self.history.assert_not_called()
        self.assertEqual(saved.read_text(), raw)

    def test_missing_history_leaves_candidate_in_place(self):
        self.history.return_value = None
        stock = dict(code='600001', price=9.9)
        tailpick._mark_box_top([stock], '2026-12-16', fetch=True)
        self.assertEqual(stock, dict(code='600001', price=9.9))


if __name__ == '__main__':
    unittest.main()
