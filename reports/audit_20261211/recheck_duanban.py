"""Offline replication and entry/exit timing audit of the existing duanban study.

Intraday corrected return is a diagnostic, not an executable stock strategy.
T+2 open/close are separate exit variants, without fees or execution constraints.
"""
import importlib.util
import json
from pathlib import Path
import time

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('duanban_study', ROOT / 'backend/backtests/bt_duanban_fanbao.py')
study = importlib.util.module_from_spec(spec)
spec.loader.exec_module(study)


def stats(frame, col):
    values = frame[col].dropna()
    return {'n': len(values), 'mean_pct': round(float(values.mean()), 4),
            'median_pct': round(float(values.median()), 4),
            'win_pct': round(float(values.gt(0).mean() * 100), 2)}


def main():
    started = time.monotonic()
    rows = []
    files = sorted(study.KDIR.glob('*.csv'))
    names = study.load_names()
    for fi, path in enumerate(files):
        code = path.stem
        name = names.get(code, '')
        if 'ST' in name.upper() or '退' in name or code.startswith(('4', '8', '92')):
            continue
        try:
            df = pd.read_csv(path, usecols=['date', 'open', 'close', 'high', 'low', 'volume', 'amount', 'pct_change'])
        except (ValueError, OSError):
            continue
        if len(df) < 60:
            continue
        df = df.dropna(subset=['close', 'pct_change']).reset_index(drop=True)
        c, o, h, v, amt, pct = (df[key].to_numpy(float) for key in ('close', 'open', 'high', 'volume', 'amount', 'pct_change'))
        sealed = study.sealed_arr(c, h, pct, code)
        streak = np.zeros(len(df), dtype=int)
        run = 0
        for i in range(len(df)):
            run = run + 1 if sealed[i] else 0
            streak[i] = run
        # Preserve even the original NaN propagation for an exact baseline replication.
        base_vol = np.full(len(df), np.nan)
        cumulative = np.concatenate([[0.0], np.cumsum(v)])
        for t in range(5, len(df)):
            base_vol[t] = (cumulative[t] - cumulative[t - 5]) / 5.0
        touch_ret = (19.7 if study.is_20pct(code) else 9.7) / 100 * .997
        for t in range(5, len(df) - 1):
            if streak[t - 1] < 1 or sealed[t] or not np.isfinite(base_vol[t]) or base_vol[t] <= 0 or c[t] <= 0 or amt[t] < study.MIN_AMOUNT:
                continue
            gap = (o[t + 1] / c[t] - 1) * 100
            bucket = '低开<0' if gap < 0 else '平开0~2' if gap < 2 else '高开2~5' if gap < 5 else '高开>=5'
            touched = h[t + 1] >= c[t] * (1 + touch_ret)
            legacy = touch_ret * 100 if touched else (c[t + 1] / o[t + 1] - 1) * 100
            intraday = ((c[t] * (1 + touch_ret) if touched else c[t + 1]) / o[t + 1] - 1) * 100
            rows.append({'code': code, 'date': str(df['date'].iloc[t])[:10],
                         'entry_date': str(df['date'].iloc[t + 1])[:10],
                         'exit_date': str(df['date'].iloc[t + 2])[:10] if t + 2 < len(df) else None,
                         'streak': int(streak[t - 1]), 'bucket': bucket, 'gap': gap,
                         'touch': bool(touched), 'legacy': legacy,
                         'intraday_corrected_NON_EXECUTABLE': intraday,
                         'next_open': (o[t + 2] / o[t + 1] - 1) * 100 if t + 2 < len(df) else np.nan,
                         'next_close': (c[t + 2] / o[t + 1] - 1) * 100 if t + 2 < len(df) else np.nan})
        if (fi + 1) % 1000 == 0:
            print(f'{fi + 1}/{len(files)} files, {len(rows)} events, {time.monotonic() - started:.1f}s', flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(OUT / 'duanban_events.csv', index=False)
    identified = frame[frame.streak >= 2]
    metrics = ['legacy', 'intraday_corrected_NON_EXECUTABLE', 'next_open', 'next_close']
    grouped = {}
    for bucket, group in identified.groupby('bucket'):
        grouped[bucket] = {key: stats(group, key) for key in metrics}
    yearly = {}
    main_group = identified[identified.bucket == '高开2~5']
    for year, group in main_group.groupby(main_group.date.str[:4]):
        yearly[year] = {key: stats(group, key) for key in metrics}
    result = {'files': len(files), 'events': len(frame),
              'event_range': [frame.date.min(), frame.date.max()],
              'by_open': grouped, 'main_by_year': yearly,
              'limitations': ['Current survivor universe and names; same as original study',
                              'No fees, slippage, lot sizes, suspension/limit-down execution model',
                              'Intraday column is non-executable for newly bought A shares',
                              'T+2 variants are diagnostic alternatives, not a validated replacement']}
    (OUT / 'duanban_recheck.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
