"""Deterministic scheduler, notification, replay-isolation and ETF probes."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'backend'))
from app import config as conf, datasource as ds, etfwatch as ew, mainwave as mw
from app import lanban, notifications, patternwatch as pw, replay as rp, scheduler as sch, sellwatch as sw, tailpick as tp, tdxwatch

results = {}


class Clock(datetime):
    minute_now = 0

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 11, 10, cls.minute_now)


def bars(n=80):
    c = np.ones(n) * 10
    return pd.DataFrame({'date': pd.bdate_range(end='2026-12-10', periods=n).strftime('%Y-%m-%d'),
                         'open': c, 'close': c, 'high': c, 'low': c * .98,
                         'volume': np.ones(n) * 1e6, 'pct_change': np.zeros(n),
                         'amount': np.ones(n) * 5e8, 'turnover': np.ones(n)})


with tempfile.TemporaryDirectory(prefix='gupiao_runtime_') as td:
    tmp = Path(td)
    cfg = conf.AppConfig()
    cfg.notification = []
    conf._config = cfg
    conf.CONFIG_FILE = tmp / 'config.json'

    captured = io.StringIO()
    with patch.object(ds, 'market_status', lambda: {'status': 'after_hours'}), \
         patch.object(ds, 'effective_trading_date', lambda: {'date': '20261211'}), \
         patch.object(sch.scanstore, 'claim_once', lambda key: True), redirect_stdout(captured):
        sch._signal_eval_job()
    results['scheduled_signal_resolve'] = captured.getvalue().strip()
    assert "name 'rp' is not defined" in results['scheduled_signal_resolve']

    # A valid morning lanban trigger reaches an undefined name after consuming dedup.
    conf._config = cfg
    cfg.scan.pattern_watch_enabled = True
    cfg.scan.pattern_fast_seconds = 45
    with ExitStack() as stack:
        for obj, attr, value in (
            (pw, 'datetime', Clock), (pw.state, 'date', '20261211'),
            (pw.state, 'prepared', True), (pw.state, 'rev_candidates', set()),
            (pw.state, 'alerted', set()), (pw.state, 'day_alerts', 0),
            (ds, 'market_status', lambda: {'status': 'trading'}),
            (ds, 'effective_trading_date', lambda: {'date': '20261211'}),
            (tdxwatch, 'latest_signals', lambda *a: {'signals': {}}),
            (rp, 'trading_dates', lambda: ['2026-12-10']),
            (rp, 'lu_codes_on', lambda d: []),
            (lanban, 'candidates', lambda: {'candidates': [{'code': '600001', 'limit_px': 11,
                                                         'streak': 2, 't1_close': 10, 'vol_ratio_1d': 2}]}),
            (ds, 'spot_quote_map', lambda codes: {'600001': {'name': '测试', 'price': 11, 'open': 10,
                                                          'change_pct': 10, 'volume_ratio': 2}}),
        ):
            stack.enter_context(patch.object(obj, attr, value))
        try:
            pw.poll_fast()
        except Exception as exc:
            results['fast_lanban_trigger'] = {'error': type(exc).__name__, 'message': str(exc),
                                              'dedup_already_consumed': '600001:lanban' in pw.state.alerted}
    assert results['fast_lanban_trigger']['message'] == "name 'nm' is not defined"

    # One notification occurs, followed by a quiet poll 20 minutes later.
    from types import SimpleNamespace
    item = SimpleNamespace(code='588000', name='测试ETF', alert_below=10, alert_below_note='测试线')
    cfg.etf.pool = [item]
    cfg.etf.vwap_enabled = False
    cfg.etf.trail_enabled = False
    cfg.etf.spike_enabled = False
    cfg.etf.rapid_enabled = False
    emitted = []
    with ExitStack() as stack:
        for obj, attr, value in (
            (ew, 'datetime', Clock), (ew, '_intraday_date', None), (ew, '_intraday_alerted', set()),
            (ew, '_intraday_peak', {}), (ew, '_alert_buffer', []), (ew, '_buffer_since', None),
            (ew, '_load_bars', lambda: {'588000': bars()}),
            (ew, '_load_state', lambda: {'588000': {'in_position': True}}),
            (ew, '_held_codes', lambda: {'588000'}),
            (ew, '_pool_codes', lambda: [('588000', '测试ETF')]),
            (ew, 'spot_map', lambda: {'588000': {'price': 10, 'pct': 0}}),
            (ew, 'push_notify_enabled', lambda cfg: True),
            (notifications, 'add', lambda *a, **kw: emitted.append(a)),
            (rp, 'trading_dates', lambda: ['2026-12-10', '2026-12-11']),
            (ds, 'effective_trading_date', lambda: {'date': '20261211'}),
        ):
            stack.enter_context(patch.object(obj, attr, value))
        Clock.minute_now = 0
        first = ew.intraday_check()
        Clock.minute_now = 20
        second = ew.intraday_check()
        results['single_alert_buffer'] = {'first_alerts': len(first['alerts']),
                                           'second_alerts': len(second['alerts']),
                                           'emitted_after_20min': len(emitted),
                                           'still_buffered': len(ew._alert_buffer)}
    assert results['single_alert_buffer'] == {'first_alerts': 1, 'second_alerts': 0, 'emitted_after_20min': 0, 'still_buffered': 1}

    # L1 uses a current quote as the opening gap, and requires today's stock bar.
    cfg.etf.pool = []
    pending = {'588000': {'launch_pending': {'date': '2026-12-10', 'ref_price': 10, 'consumed': False}}}
    for include_today in (False, True):
        with ExitStack() as stack:
            for obj, attr, value in (
                (ew, '_intraday_date', None), (ew, '_intraday_alerted', set()),
                (ew, '_alert_buffer', []), (ew, '_buffer_since', None),
                (ew, '_pool_codes', lambda: [('588000', '测试ETF')]),
                (ew, 'spot_map', lambda: {'588000': {'price': 10.2, 'open': 9.8, 'pct': 2}}),
                (ew, '_load_bars', lambda: {'588000': bars()}),
                (ew, '_load_state', lambda: json.loads(json.dumps(pending))),
                (ew, '_held_codes', lambda: set()), (ew, '_persist_state', lambda state: None),
                (ew, 'push_notify_enabled', lambda cfg: False),
                (rp, 'trading_dates', lambda: ['2026-12-10', '2026-12-11'] if include_today else ['2026-12-10']),
                (ds, 'effective_trading_date', lambda: {'date': '20261211'}),
            ):
                stack.enter_context(patch.object(obj, attr, value))
            response = ew.intraday_check()
            results[f'l1_today_in_stock_cache_{include_today}'] = response['alerts']
    assert not any('追入窗口' in a['kind'] for a in results['l1_today_in_stock_cache_False'])
    assert any('追入窗口' in a['kind'] for a in results['l1_today_in_stock_cache_True'])

    # Three-day-old low-buy candidates are still activated as if for the next day.
    old_watch = {'created': '20261207', 'active_date': '20261208',
                 'items': [{'code': '600001', 'name': '测试', 'zone_lo': 10, 'zone_hi': 10.3, 'stop': 9}]}
    with patch.object(tp, 'datetime', Clock), patch.object(tp, '_load_watch', lambda: old_watch), \
         patch.object(tp, '_save_watch', lambda state: None), patch.object(tp, '_LOWBUY_ALERTED', set()), \
         patch.object(ds, 'effective_trading_date', lambda: {'date': '20261211', 'market_status': 'trading'}), \
         patch.object(ds, 'spot_quote_map', lambda codes: {'600001': {'price': 10.1}}):
        results['expired_lowbuy_watch'] = tp.watch_check()
    assert len(results['expired_lowbuy_watch']['alerts']) == 1

    # Window uses signal day's preceding close, rather than signal day's close.
    df = bars()
    df.loc[df.index[-1], ['close', 'low']] = [11, 10.5]
    with patch.object(ds, 'effective_trading_date', lambda: {'date': '20261210'}), \
         patch.object(ds, 'stock_history', lambda *a, **kw: df):
        results['lowbuy_anchor'] = tp.build_buy_watch([{'code': '600001', 'name': '测试', 'pool': 'strategy'}])
    assert results['lowbuy_anchor'][0]['zone_hi'] < results['lowbuy_anchor'][0]['stop']

    # Replay changes sellwatch's global history reader while another call can use it.
    cfg = conf.AppConfig()
    cfg.market_regime.ignition_enabled = False
    cfg.market_regime.ignition_min_breadth = 0
    cfg.market_regime.momentum_dead_zone_enabled = False
    cfg.market_filter.vp_combo_filter_enabled = False
    cfg.market_filter.a_kill_skip_enabled = False
    frame = bars()
    frame.loc[65, ['pct_change', 'close', 'high']] = [10, 11, 11]
    dates = frame.date.tolist()
    entered, release = threading.Event(), threading.Event()
    worker_errors = []

    def pause_eval(*a, **kw):
        entered.set()
        release.wait(3)
        return []

    def run_replay():
        try:
            rp.replay(dates[65])
        except Exception as exc:
            worker_errors.append(str(exc))

    with ExitStack() as stack:
        for obj, attr, value in (
            (rp, 'REPLAY_DIR', tmp / 'replay'), (rp, 'effective_config', lambda: cfg),
            (rp, '_load_bars', lambda: {'600001': frame}), (rp, '_bars', {'600001': frame}),
            (rp, '_dlists', {'600001': dates}), (rp, 'trading_dates', lambda: dates),
            (ds, 'stock_code_names', lambda: {'600001': '测试'}),
            (mw, '_strategy_wash_reversal', lambda d, r: {'hit': True, 'stage': 'trigger', 'strength': 8}),
            (sw, '_evaluate', pause_eval),
        ):
            stack.enter_context(patch.object(obj, attr, value))
        worker = threading.Thread(target=run_replay)
        worker.start()
        try:
            active = entered.wait(3)
            leaked = sw._completed_history('600999') if active else None
            results['replay_global_reader'] = {'replay_active': active,
                                                'unrelated_code_got_replay_history': leaked is not None,
                                                'history_rows': len(leaked) if leaked is not None else 0}
        finally:
            release.set()
            worker.join(5)
        results['replay_worker_errors'] = worker_errors
    assert results['replay_global_reader']['unrelated_code_got_replay_history']

results['frontend_missing_features'] = {
    name: not any(name in p.read_text() for p in (ROOT / 'frontend/src').rglob('*')
                  if p.suffix in ('.ts', '.vue'))
    for name in ('/api/duanban', '/api/tailpick')}
(OUT / 'runtime_probes.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
for key, value in results.items():
    print(key, json.dumps(value, ensure_ascii=False))
print('All asserted reproductions observed.')
