"""Offline reproductions of integration gaps. Only temporary state is written."""
import ast
from contextlib import ExitStack
from datetime import date, datetime
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'backend'))
from app import config as conf, datasource as ds, duanbanwatch as dw
from app import etfwatch as ew, market_scan as ms, replay as rp, sellwatch as sw, signalstore as ss

results = {}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 11, 9, 27)


class Day(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 11)


with tempfile.TemporaryDirectory(prefix='gupiao_probes_') as td:
    tmp = Path(td)
    cfg = conf.AppConfig()
    cfg.notification = []
    cfg.scan.signal_track_enabled = True
    conf._config = cfg
    conf.CONFIG_FILE = tmp / 'config.json'

    # Use the datasource's actual pre-open date policy, rather than a mocked answer.
    state = {'date': '2026-12-10', 'items': [{'code': '600001', 'name': '测试', 'streak': 2}]}
    with patch.object(ds, 'datetime', Clock), patch.object(ds, 'date', Day), \
         patch.object(ds, '_trading_dates_back', lambda n: ['20261209', '20261210']), \
         patch.object(ds, 'cache', ds.TTLCache()), patch.object(dw, '_load', lambda: state), \
         patch.object(ds, 'spot_quote_map', lambda codes: {'600001': {'price': 10.3, 'pre_close': 10}}):
        results['auction_at_real_0927'] = {'effective': ds.effective_trading_date(),
                                           'result': dw.auction_check(push=False)}
    assert results['auction_at_real_0927']['result'].get('reason') == '生成日不触发'

    # Default signal recording date compared with hyphenated daily-bar dates.
    bars = pd.DataFrame({'date': pd.bdate_range('2026-11-30', periods=12).strftime('%Y-%m-%d'),
                         'close': np.arange(10, 22), 'high': np.arange(11, 23), 'low': np.arange(9, 21)})
    signal = {'code': '600001', 'name': '测试', 'strategy': '测试策略', 'stage': 'trigger', 'price': 10}
    with patch.object(ss, 'DATA', tmp / 'signals'), \
         patch.object(ds, 'effective_trading_date', lambda: {'date': '20261130'}):
        ss.record_batch([signal], source='audit')
        for _ in range(5):
            ss.resolve_pending(bars={'600001': bars})
        compact = ss.list_signals()[0]
        ss.record_batch([signal], source='audit', tdate='2026-11-30')
        ss.resolve_pending(bars={'600001': bars})
        formatted = next(x for x in ss.list_signals() if x['tdate'] == '2026-11-30')
        results['signal_date_format'] = {'default': compact, 'hyphenated_control': formatted}
    assert compact['outcome']['status'] == 'no_data'
    assert formatted['outcome']['status'] == 'resolved'

    # Real scan orchestration: whether a compact date bypasses two enabled gates.
    cfg.market_regime.enabled = False
    cfg.market_regime.ignition_enabled = True
    cfg.market_regime.ignition_min_breadth = 0
    cfg.fundamental_filter.enabled = False
    comparisons = {}
    for mode in ('bomb', 'momentum'):
        cfg.market_regime.ignition_bomb_gate_enabled = mode == 'bomb'
        cfg.market_regime.momentum_dead_zone_enabled = mode == 'momentum'
        for day, calendar in [('20261211', ['2026-12-10', '2026-12-11']),
                              ('2026-12-11', ['2026-12-10', '2026-12-11']),
                              ('2026-12-11', ['2026-12-10'])]:
            candidates_reached = []

            def candidate_fetch(**kwargs):
                candidates_reached.append(True)
                return [], {}, {}

            with ExitStack() as stack:
                for obj, attr, value in (
                    (ms, 'effective_config', lambda: cfg.model_copy(deep=True)),
                    (ds, 'effective_trading_date', lambda: {'date': day, 'label': day, 'market_label': '交易中', 'is_closed': False}),
                    (ds, 'market_regime', lambda **kw: {'bull': True, 'degraded': False}),
                    (ds, 'ignition_premium', lambda *a, **kw: {'median': 4, 'degraded': False, 'n': 20}),
                    (ds, 'limit_up_pool_codes', candidate_fetch),
                    (ds, 'limit_up_pool_detail', lambda *a, **kw: [{}] * 100),
                    (rp, 'trading_dates', lambda: calendar),
                    (rp, 'market_sentiment', lambda: {'2026-12-10': {'bomb_rate': 90}}),
                    (rp, 'market_momentum', lambda *a: {'2026-12-10': -2}),
                ):
                    stack.enter_context(patch.object(obj, attr, value))
                result = ms.scan_market()
                suffix = ':calendar_missing_today' if len(calendar) == 1 else ''
                comparisons[f'{mode}:{day}{suffix}'] = {'candidate_stage_reached': bool(candidates_reached),
                                                 'paused': result.get('paused_by_ignition', False),
                                                 'note': result.get('note'), 'ignition': ms.state.ignition}
    results['live_gate_date_format'] = comparisons
    assert comparisons['bomb:20261211']['candidate_stage_reached']
    assert comparisons['bomb:2026-12-11']['paused']
    assert comparisons['momentum:20261211']['candidate_stage_reached']
    assert comparisons['momentum:2026-12-11']['paused']
    assert comparisons['bomb:2026-12-11:calendar_missing_today']['candidate_stage_reached']
    assert comparisons['momentum:2026-12-11:calendar_missing_today']['candidate_stage_reached']

    # Completed T+1 result currently remains hidden until T+10 is available.
    partial = {'code': '600001', 'tdate': '2026-11-30', 'direction': 'up'}
    ss._resolve_one(partial, {'600001': bars.iloc[:2]})
    results['partial_horizon'] = {'outcome': partial['outcome'], 't1_summary': ss._agg([partial], 't1')}
    assert 'r_t1' in partial['outcome'] and ss._agg([partial], 't1')['n'] == 0

    # The public replay edge cases should return structured failures, not crash.
    for tag, dates in [('empty_cache', []), ('no_previous_limitup_pool', ['2026-12-10', '2026-12-11'])]:
        with patch.object(rp, 'trading_dates', lambda: dates), patch.object(rp, '_load_bars', lambda: {}), \
             patch.object(rp, 'lu_codes_on', lambda d: []), patch.object(ds, 'stock_code_names', lambda: {}), \
             patch.object(rp, 'effective_config', lambda: cfg), patch.object(rp, 'REPLAY_DIR', tmp / tag):
            try:
                result = rp.replay('2026-12-11')
                results[f'replay_{tag}'] = result
            except Exception as exc:
                results[f'replay_{tag}'] = {'error_type': type(exc).__name__, 'message': str(exc)}
    assert results['replay_empty_cache']['error_type'] == 'IndexError'
    assert results['replay_no_previous_limitup_pool']['error_type'] == 'TypeError'

    # Test GET routes / CRUD with ASGI in process; do not start lifespan jobs.
    import asyncio
    import httpx
    from app import main as api

    async def api_checks():
        responses = []
        cfg.notification = [conf.NotifierConfig(enabled=False, smtp_password='AUDIT_SENTINEL')]
        with patch.object(ds, 'stock_code_names', lambda: {'600001': '测试'}):
            transport = httpx.ASGITransport(app=api.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url='http://audit') as client:
                for method, url, body in [
                    ('GET', '/api/version', None), ('GET', '/gupiao/api/version', None),
                    ('GET', '/api/config', None), ('POST', '/api/watchlist', {'code': '600001'}),
                    ('PUT', '/api/watchlist/order', {'codes': ['600001']}),
                    ('POST', '/api/holdings', {'code': '600001', 'cost': 10}),
                    ('PUT', '/api/holdings/600001/cost', {'cost': 11}),
                    ('DELETE', '/api/holdings/600001', None),
                    ('DELETE', '/api/watchlist/600001', None),
                    ('POST', '/api/watchlist', {'code': 'BAD'}),
                ]:
                    response = await client.request(method, url, json=body)
                    payload = response.json()
                    row = {'method': method, 'url': url, 'status': response.status_code,
                           'envelope_keys': list(payload)}
                    if url == '/api/config':
                        row['unauthenticated_password_unmasked'] = any(
                            c.get('smtp_password') == 'AUDIT_SENTINEL'
                            for c in payload['data']['notification'])
                    responses.append(row)
        cfg.notification = []
        return responses

    results['api_smoke'] = asyncio.run(api_checks())

(OUT / 'integration_probes.json').write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str))
for name, value in results.items():
    print(name, json.dumps(value, ensure_ascii=False, default=str))
print('All asserted reproductions observed.')
