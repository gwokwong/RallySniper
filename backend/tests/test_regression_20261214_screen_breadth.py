"""离线核对点火提醒、扫描快照和邮件档位，发送与存储都隔离。"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, ignitionwatch as iw, main, market_scan as ms, scheduler, tailpick


class ScreenBreadthTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = config.AppConfig(notification=[config.NotifierConfig(enabled=True)])
        self.cfg.market_regime.ignition_sustain_checks = 1
        self.cfg.market_regime.ignition_tier_breadth = 100
        self.eff = dict(date='20261214', label='周一', is_closed=False, market_label='交易中')
        self.saved = {}
        for obj, name, value in [(ms, 'state', ms.MarketScanState()), (iw, 'state', iw.IgnitionState()),
                                 (iw, 'STATE_FILE', root / 'ignition.json'), (tailpick, 'STATE_DIR', root)]:
            self.stack.enter_context(patch.object(obj, name, value))
        for obj, name, value in [(ms, 'effective_config', self.cfg), (iw, 'effective_config', self.cfg),
                                 (scheduler, 'load_config', self.cfg), (tailpick, 'load_config', self.cfg),
                                 (ds, 'effective_trading_date', self.eff), (ms, 'last_scan_persisted', self.saved),
                                 (tailpick.notifications, 'add', None), (scheduler.notifications, 'add_market_signals', None),
                                 (scheduler.signalstore, 'record_batch', None), (ms, 'persist_last_scan', None)]:
            self.stack.enter_context(patch.object(obj, name, return_value=value))
        self.mail = self.stack.enter_context(patch.object(scheduler.notifier, 'broadcast', return_value=[]))

    def test_confirmation_recovers_same_day_breadth_and_does_not_infer_zero(self):
        clock = self.stack.enter_context(patch.object(iw, 'datetime', wraps=datetime))
        clock.now.return_value = datetime(2026, 12, 14, 13, 45)
        for obj, key, value in [(ds, 'market_status', {'status': 'trading'}),
                                (ds, 'ignition_premium', {'median': 4., 'n': 80}),
                                (iw.patternwatch, 'ignition_picks', {}), (main.replay, 'market_sentiment', {})]:
            self.stack.enter_context(patch.object(obj, key, return_value=value))
        for n, label in [(67, '试错档'), (100, '全仓档'), (0, '档位未知')]:
            iw.state = iw.IgnitionState()
            with patch.object(ds, 'limit_up_pool_detail', return_value=[{}] * n):
                iw.check()
            self.assertIn(label, self.mail.call_args.args[1])
            iw.state = iw.IgnitionState()
            iw._load_persisted()
            state = main.ignition_status()['data']['state']
            self.assertEqual((state['tier'], state['today_zt'], state['confirmed_time']), (label, n or None, '13:45'))
        clock.now.return_value = datetime(2026, 12, 15, 9)
        iw.state = iw.IgnitionState()
        iw._load_persisted()
        self.assertIsNone(iw.state.tier)

    def test_tail_mail_and_screen_use_same_scan_across_processes(self):
        ms.state.scan_date = '20261214'
        ms.state.last_scan = '2026-12-14T10:00:00'
        ms.state.config_key = ms.scan_config_key(self.cfg)
        ms.state.ignition = {'size_tier': 'full'}
        stored = dict(ms.state.snapshot(), outcome='complete', last_scan='2026-12-14T14:40:00',
                      ignition={'size_tier': 'probe', 'today_zt': 67, 'ignited': True})
        self.saved.update(snapshot=stored, signals=[{'date': '20261214', 'code': '600001'}])
        row = dict(code='600001', name='测试', price=10, pct=3, pool='strategy', signal='抄底', amount_yi=5)
        result = dict(date='2026-12-14', stocks=[row], tech_note='', etf=dict(buy=[], dip=[], review=[]))
        self.stack.enter_context(patch.object(tailpick, 'compose', return_value=result))
        data = main.market_signals()['data']
        self.assertEqual(data['snapshot']['ignition']['size_tier'], 'probe')
        self.assertEqual(data['signals'], self.saved['signals'])
        tailpick.push()
        self.assertIn('14:40:00 全市场扫描 · 试错档', self.mail.call_args.args[2])
        stored.update(outcome='paused')
        tailpick.push()
        self.assertIn('策略暂停开新仓', self.mail.call_args.args[2])
        ms.state.last_scan = '2026-12-14T14:41:00'
        ms.state.outcome = 'failed'
        self.assertEqual(main.market_signals()['data']['snapshot']['outcome'], 'failed')
        tailpick.push()
        self.assertIn('暂无有效扫描', self.mail.call_args.args[2])
        # 只校验不出现档位词「试错档」；策略命中段的固定文案「可小仓试错」属正常表述
        self.assertNotIn('试错档', self.mail.call_args.args[2])

    def test_full_market_mail_has_no_fixed_probe_message(self):
        result = {'success': True, 'signals': [{'code': '600001', 'stage': 'watch'}],
                  'ignition': {'today_zt': 100, 'size_tier': 'full'}}
        with patch.object(ms, 'scan_market', return_value=result):
            scheduler.run_market_push('14:40')
        body = self.mail.call_args.args[2]
        self.assertIn('全仓档', body)
        self.assertNotIn('试错档', body)


if __name__ == '__main__':
    unittest.main()
