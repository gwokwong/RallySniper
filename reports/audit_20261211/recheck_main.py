"""Rebuild five-year strategy signals into a disposable directory, then summarize.

The original engine's close-price fills and execution limitations are preserved.
This run verifies reproducibility, not live tradability or portfolio performance.
"""
import json
from pathlib import Path
import sys
import tempfile

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'backend'))
from app.config import effective_config
from backtests import bt5y_engine as engine, bt5y_report as report


def summarize(frame):
    if frame.empty:
        return {'n': 0}
    stats = report.summarize(frame.sort_values('date'), 'r_s')
    stats['limitup_entry_pct'] = round(float((frame.pct >= 9.8).mean() * 100), 2)
    stats['forced_exit_pct'] = round(float(frame.exit_s_reason.eq('超时强平').mean() * 100), 2)
    return stats


def main():
    cfg = effective_config()
    with tempfile.TemporaryDirectory(prefix='gupiao_engine_audit_') as td:
        engine.OUTDIR = Path(td)
        engine.main()
        frame = pd.read_csv(engine.OUTDIR / 'signals.csv', dtype={'code': str})
        frame['date'] = pd.to_datetime(frame.date)
        old = pd.read_csv(ROOT / 'backend/backtests/bt5y/signals.csv', dtype={'code': str})
        old_keys = set(zip(old.date, old.code, old.strategy))
        new_keys = set(zip(frame.date.dt.strftime('%Y-%m-%d'), frame.code, frame.strategy))
        valid = frame[frame.hold_s > 0].copy()
        prem, bomb, mom = valid.premium, valid.bomb_rate_prev, valid.mom5_prev
        gate = (prem >= 3) & (bomb.isna() | (bomb <= 45)) & ~((mom >= -5) & (mom < 0))
        wash = valid.strategy.eq('洗盘反包')
        main_board = valid.board.eq('main') & (valid.price <= 100)
        novp = ~valid.vp_skip.astype(bool)
        legacy_pool = valid[gate & wash & main_board & novp]
        legacy = report.dedupe(legacy_pool, 'exit_s_date')
        # Apply the current breadth and turnover thresholds as far as saved factors permit.
        current = legacy_pool.copy()
        breadth = cfg.market_regime.ignition_min_breadth
        turnover = cfg.market_filter.turnover_max
        if breadth > 0:
            current = current[current.n_zt >= breadth]
        if turnover > 0:
            current = current[current.turnover.isna() | (current.turnover <= turnover)]
        current = report.dedupe(current, 'exit_s_date')
        by_strategy = {}
        for name, group in valid[novp].groupby('strategy'):
            by_strategy[name] = summarize(report.dedupe(group, 'exit_s_date'))
        years = {str(year): summarize(group) for year, group in current.groupby(current.date.dt.year)}
        months = current.groupby(current.date.dt.strftime('%Y-%m')).r_s.sum().sort_values(ascending=False)
        # Required simultaneous capital if every signal were bought for 10,000, before settlement constraints.
        counts = []
        for day in pd.date_range(current.date.min(), pd.to_datetime(current.exit_s_date).max(), freq='B'):
            counts.append(int(((current.date <= day) & (pd.to_datetime(current.exit_s_date) >= day)).sum()))
        result = {'raw_rows': len(frame), 'old_raw_rows': len(old),
                  'same_signal_keys': old_keys == new_keys,
                  'only_new_signal_keys': len(new_keys - old_keys),
                  'only_old_signal_keys': len(old_keys - new_keys),
                  'last_zero_hold_removed': int((frame.hold_s == 0).sum()),
                  'legacy_report_mask_rebuilt': summarize(legacy),
                  'current_breadth_turnover_factor_subset': summarize(current),
                  'current_thresholds': {'breadth_min': breadth, 'turnover_max': turnover},
                  'current_subset_by_year': years,
                  'by_strategy_no_gates': by_strategy,
                  'max_simultaneous_positions_at_10000_each': max(counts, default=0),
                  'top_months_sum_return_pct': months.head(8).to_dict(),
                  'limitations': ['Close fills, no fees or limit order execution; same original engine',
                                  'Current subset only applies saved breadth/turnover factors; not a full live replay',
                                  'Survivor universe/current stock names, no independent out-of-sample interval',
                                  'Per-trade sum is not a constrained portfolio equity curve']}
        current.to_csv(OUT / 'main_current_subset.csv', index=False)
        (OUT / 'main_recheck.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
