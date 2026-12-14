"""Compare the archived tailpick percentage-unit bug with native pct_change units."""
from collections import defaultdict
import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
KDIR = ROOT / 'backend/data/kline_cache_5y'


def summarize(arrays):
    values = np.concatenate(arrays) if arrays else np.array([])
    values = values[np.isfinite(values)]
    return {'n': len(values), 'mean': round(float(values.mean()), 4),
            'median': round(float(np.median(values)), 4),
            'win': round(float((values > 0).mean() * 100), 2)} if len(values) else {'n': 0}


def main():
    names = json.loads((ROOT / 'backend/data/code_names.json').read_text())
    groups = defaultdict(list)
    leader = defaultdict(list)
    bounds = [(0, 2), (2, 3), (3, 5), (5, 7), (7, 9.5), (9.5, 11)]
    for path in sorted(KDIR.glob('*.csv')):
        code = path.stem
        name = names.get(code, '')
        if 'ST' in name.upper() or '退' in name or code.startswith(('4', '8', '92')):
            continue
        try:
            df = pd.read_csv(path, usecols=['date', 'open', 'close', 'high', 'amount', 'pct_change'])
        except (ValueError, OSError):
            continue
        if len(df) < 40:
            continue
        c, o, h, amt, pct = (df[key].to_numpy(float) for key in ('close', 'open', 'high', 'amount', 'pct_change'))
        length = len(df) - 6
        valid = (amt[:length] >= 2e8) & np.isfinite(c[:length]) & (c[:length] > 0)
        with np.errstate(divide='ignore', invalid='ignore'):
            r_open = (o[1:length + 1] / c[:length] - 1) * 100
            r_close = (c[1:length + 1] / c[:length] - 1) * 100
            r5 = (c[5:length + 5] / c[:length] - 1) * 100
        scale = 2 if code.startswith(('300', '301', '688', '689')) else 1
        threshold = 19.7 if scale == 2 else 9.7
        for mode, multiplier in [('original_x100', 100), ('native_percent', 1)]:
            p = pct * multiplier
            sealed = (c >= h - 1e-9) & (p >= threshold)
            streak = np.zeros(len(df), dtype=int)
            for t in range(1, len(df)):
                streak[t] = streak[t - 1] + 1 if sealed[t - 1] else 0
            pv = p[:length] / scale
            for lo, hi in bounds:
                mask = valid & ~sealed[:length] & (pv >= lo) & (pv < hi)
                bucket = f'{lo:g}-{hi:g}%'
                for metric, arr in [('next_open', r_open), ('next_close', r_close), ('next5_close', r5),
                                    ('actual_change_pct', pct[:length] / scale)]:
                    groups[(mode, bucket, metric)].append(arr[mask])
            mask = valid & sealed[:length]
            groups[(mode, '涨停/近涨停', 'next_open')].append(r_open[mask])
            # Match the leader study's t>=21, nonsealed, positive 0~9.5 bins.
            lmask = valid & (np.arange(length) >= 21) & (p[:length] < threshold) & (c[:length] < h[:length] - 1e-9) & (pv >= 0) & (pv < 9.5)
            for label, extra in [('全部对照', np.ones(length, dtype=bool)),
                                 ('昨日连板>=2', streak[:length] >= 2),
                                 ('成交额>=10亿', amt[:length] >= 1e9)]:
                leader[(mode, label)].append(r_open[lmask & extra])
    result = {'tailpick': {}, 'leader': {}}
    for (mode, bucket, metric), arrays in groups.items():
        result['tailpick'].setdefault(mode, {}).setdefault(bucket, {})[metric] = summarize(arrays)
    for (mode, label), arrays in leader.items():
        result['leader'].setdefault(mode, {})[label] = summarize(arrays)
    result['note'] = 'Close-fill event study only, no fees, slippage or capital constraint; no new trading recommendation.'
    (OUT / 'tailpick_recheck.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
