"""Entry-time sensitivity on the same 665 selected signals, not a new portfolio."""
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'backend'))
from app import mainwave as mw
from app.config import effective_config
from backtests.bt5y_engine import fast_exit, board_of, TH_MAP


def stats(values):
    values = pd.Series(values).dropna()
    return {'n': len(values), 'mean_pct': round(float(values.mean()), 4),
            'median_pct': round(float(values.median()), 4),
            'win_pct': round(float(values.gt(0).mean() * 100), 2)}


def main():
    source = pd.read_csv(OUT / 'main_current_subset.csv', dtype={'code': str})
    rules = effective_config().sell.model_dump()
    output = []
    for code, group in source.groupby('code'):
        frame = pd.read_csv(ROOT / 'backend/data/kline_cache_5y' / f'{code}.csv')
        d = mw._indicators(frame, code, code)
        dates = d.date.astype(str).str[:10].tolist()
        c, o, h, lo, pct, vol, ma5, ma10, ma20 = (
            d[key].to_numpy(float) for key in ('close', 'open', 'high', 'low', 'pct_change', 'volume', 'ma5', 'ma10', 'ma20'))
        base = pd.Series(vol).rolling(5).mean().shift(1).to_numpy()
        vr = np.divide(vol, base, out=np.ones_like(vol), where=np.isfinite(base) & (base > 0))
        sealed = (pct >= TH_MAP[board_of(code)]) & (c >= h * .995)
        for row in group.itertuples():
            i = dates.index(row.date)
            entry = i + 1
            if entry >= len(d) - 1 or o[entry] <= 0:
                continue
            exit_ = fast_exit(c, o, h, lo, pct, vol, ma5, ma10, ma20,
                              vr, sealed, dates, entry, rules, o[entry], trail_ma10=False)
            ret = (c[exit_['i']] / o[entry] - 1) * 100
            output.append({'code': code, 'signal_date': row.date, 'entry_date': dates[entry],
                           'exit_date': dates[exit_['i']], 'return_pct': ret,
                           'signal_day_sealed': bool(sealed[i]),
                           'entry_day_one_price_limitup': bool(sealed[entry] and abs(h[entry] - lo[entry]) < .011),
                           'entry_gap_pct': (o[entry] / c[i] - 1) * 100})
    frame = pd.DataFrame(output)
    frame.to_csv(OUT / 'main_execution_sensitivity.csv', index=False)
    results = {'source_signals': len(source), 'next_open_earliest_next_day_confirm': stats(frame.return_pct),
               'with_example_roundtrip_cost_0_3pct': stats(frame.return_pct - .3),
               'signal_day_sealed_n': int(frame.signal_day_sealed.sum()),
               'next_entry_one_price_limitup_n': int(frame.entry_day_one_price_limitup.sum()),
               'notes': ['Same selected signals; holding overlap was selected using original close-fill exits',
                         'Buy at next open, sell at earliest following session close using original fast_exit',
                         'No buy/sell fill guarantee, suspension/limit-down model, or portfolio capital constraints',
                         '0.3pct cost is an illustrative scenario, not an actual fee schedule',
                         'Not a complete next-open strategy or independent out-of-sample validation']}
    (OUT / 'main_execution_sensitivity.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
