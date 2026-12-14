"""Offline ETF S4 timing, fees and research/live formula comparisons."""
import ast
import json
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'backend'))
from app import config as conf, etfwatch as ew


def run(df, formula, lag, fee):
    c, o, v = (df[k].to_numpy(float) for k in ('close', 'open', 'volume'))
    s = pd.Series(c)
    mid = s.rolling(20).mean()
    up = mid + 2 * s.rolling(20).std(ddof=0)
    bw = (up - mid) * 2 / mid * 100
    q = bw.rolling(60, min_periods=10).quantile(.25).shift(1 if formula == 'research' else 2)
    squeeze = bw.shift(1) <= np.maximum(q * 1.1, 6)
    vbase = pd.Series(v).rolling(5).mean().shift(1 if formula == 'research' else 0)
    buy = (s > up) & squeeze & (pd.Series(v) >= 1.2 * vbase)
    sell = s < mid
    pos, eq, trades = False, 1., 0
    pending = None
    values = []
    for i in range(20, len(df)):
        if lag:
            if pos:
                eq *= o[i] / c[i - 1]
            if pending == 'buy' and not pos:
                pos, trades = True, trades + 1
                eq *= 1 - fee
            elif pending == 'sell' and pos:
                pos, trades = False, trades + 1
                eq *= 1 - fee
            if pos:
                eq *= c[i] / o[i]
            pending = 'buy' if not pos and buy.iloc[i] else 'sell' if pos and sell.iloc[i] else None
        else:
            if pos:
                eq *= c[i] / c[i - 1]
            if not pos and buy.iloc[i]:
                pos, trades = True, trades + 1
                eq *= 1 - fee
            elif pos and sell.iloc[i]:
                pos, trades = False, trades + 1
                eq *= 1 - fee
        values.append(eq)
    return values, trades, set(df.loc[buy, 'date'].astype(str))


def main():
    source = ROOT / 'backend/backtests/backtest_etf_strategies.py'
    tree = ast.parse(source.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in ('metrics', 'run_single')]
    namespace = {'np': np, 'pd': pd, 'Any': Any, 'hist': {}}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), namespace)
    results = {}
    gaps = {}
    for path in sorted((ROOT / 'backend/backtests/etf_hist').glob('*.csv')):
        if path.stem == '511260':
            continue
        df = pd.read_csv(path)
        gap = (df.open / df.close.shift(1) - 1) * 100
        unusual = df.loc[gap.abs() > 25, ['date', 'open', 'close', 'high', 'low', 'degraded']].copy()
        if not unusual.empty:
            unusual['gap_pct'] = gap[gap.abs() > 25]
            gaps[path.stem] = unusual.to_dict('records')
        namespace['hist'][path.stem] = df
        original = namespace['run_single'](path.stem, 'S4')
        row = {'original_function': original}
        for formula, lag, fee in [('research', False, 0), ('research', True, .0005),
                                   ('live', False, 0), ('live', True, .0005)]:
            values, trades, signals = run(df, formula, lag, fee)
            key = f'{formula}_next_open' if lag else f'{formula}_same_close'
            metric = namespace['metrics'](pd.Series(values, index=pd.to_datetime(df.date.iloc[20:])), trades, 0)
            metric['buy_condition_days'] = len(signals)
            row[key] = metric
            if formula == 'research' and not lag:
                assert metric['cagr'] == original['cagr'] and metric['trades'] == original['trades']
                original_signals = signals
            elif formula == 'live' and not lag:
                row['different_buy_condition_days'] = len(signals ^ original_signals)
        results[path.stem] = row
    # Actual _eval_item reads the common indicator's hardcoded 2-sigma upper band.
    ec2 = conf.EtfConfig()
    ec3 = ec2.model_copy(deep=True)
    ec3.bb_std = 3
    close = np.tile([9.8, 10.2], 40)
    df = pd.DataFrame({'date': pd.bdate_range(end='2026-12-10', periods=80).strftime('%Y-%m-%d'),
                       'close': close, 'open': close, 'high': close, 'low': close * .99,
                       'volume': np.ones(80) * 1e6, 'pct_change': np.zeros(80)})
    r2 = ew._eval_item('588000', '测试', df, '2026-12-10', ec2, False)
    r3 = ew._eval_item('588000', '测试', df, '2026-12-10', ec3, False)
    param_probe = {'bb_std_2': r2['readings']['bb_up'], 'bb_std_3': r3['readings']['bb_up'],
                   'expected_bb_std_3': round(float(pd.Series(close).tail(20).mean() + 3 * pd.Series(close).tail(20).std(ddof=0)), 3)}
    assert param_probe['bb_std_2'] == param_probe['bb_std_3'] != param_probe['expected_bb_std_3']
    output = {'etfs': results, 'bb_std_probe': param_probe,
              'notes': ['Original research functions extracted through AST, no external data requests',
                        'Next-open variants: S4 decisions at close, execute next open, 5bp per side',
                        'Diagnostic historical comparisons, no slippage/capital or independent out-of-sample validation']}
    (OUT / 'etf_recheck.json').write_text(json.dumps(output, ensure_ascii=False, indent=2))
    (OUT / 'etf_large_gaps.json').write_text(json.dumps(gaps, ensure_ascii=False, indent=2))
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
