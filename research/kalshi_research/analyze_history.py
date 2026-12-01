"""Direction-only diagnostics on official settled KXBTC15M market metadata.

No orderbook, entry quote, trade fill, or profit inference is made here.
The fixed study spans closes 2026-04-01 inclusive through 2026-12-01 exclusive.
Apr-Sep is the initial period; Oct-Nov is a chronological descriptive check.
This is not an untouched, preregistered confirmatory trading experiment.

Usage: python analyze_history.py
Dependency: numpy. Inputs and outputs are relative to this file.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from math import sqrt
from pathlib import Path
from statistics import NormalDist

import numpy as np

ROOT = Path(__file__).resolve().parent
UTC = timezone.utc
START = datetime(2026, 4, 1, tzinfo=UTC)
SPLIT = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 12, 1, tzinfo=UTC)
INTERVAL = timedelta(seconds=900)
DECISION_DELAY_SECONDS = 30
BOOTSTRAP_REPLICATES = 10000
SEED = 20261130

PERIODS = {
    'initial_apr_sep': (START, SPLIT),
    'chronological_check_oct_nov': (SPLIT, END),
    'all_apr_nov': (START, END),
}


def parse_time(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if result.tzinfo is None:
            result = result.replace(tzinfo=UTC)
        return result.astimezone(UTC)
    except (ValueError, TypeError):
        try:
            seconds = float(value)
            if seconds > 1e11:
                seconds /= 1000
            return datetime.fromtimestamp(seconds, UTC)
        except (ValueError, TypeError, OverflowError):
            return None


def parse_number(value):
    if value in ('', None):
        return None
    try:
        result = Decimal(str(value).replace(',', '').replace('$', '').strip())
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def wilson(wins, count):
    if count == 0:
        return None
    z = NormalDist().inv_cdf(.975)
    p = wins / count
    center = (p + z*z/(2*count))/(1 + z*z/count)
    radius = z*sqrt(p*(1-p)/count + z*z/(4*count*count))/(1 + z*z/count)
    return [center-radius, center+radius]


def day_bootstrap(observations, start, end, seed):
    """Resample complete UTC days, including zero-trade days, with replacement.

    Preserves within-day dependence; does not account for dependence across days,
    model selection, or nonstationary regime changes.
    """
    if not observations:
        return None
    days = (end-start).days
    wins = np.zeros(days, dtype=np.int64)
    counts = np.zeros(days, dtype=np.int64)
    for obs in observations:
        index = (obs['close']-start).days
        counts[index] += 1
        wins[index] += int(obs['correct'])
    rng = np.random.default_rng(seed)
    indices = rng.integers(0, days, size=(BOOTSTRAP_REPLICATES, days))
    drawn_counts = counts[indices].sum(axis=1)
    drawn_wins = wins[indices].sum(axis=1)
    valid = drawn_counts > 0
    rates = drawn_wins[valid]/drawn_counts[valid]
    return {
        'confidence_level': .95,
        'percentile_interval': [float(x) for x in np.quantile(rates, [.025, .975])],
        'replicates': BOOTSTRAP_REPLICATES,
        'nonempty_replicates': int(valid.sum()),
        'calendar_days': days,
        'days_with_observations': int((counts > 0).sum()),
        'seed': seed,
        'interpretation': 'UTC-day cluster percentile bootstrap; descriptive, not corrected for model search or cross-day dependence.',
    }


def summarize(observations, start, end, seed):
    selected = [o for o in observations if start <= o['close'] < end]
    n = len(selected)
    wins = sum(o['correct'] for o in selected)
    return {
        'n': n, 'correct': wins, 'incorrect': n-wins,
        'accuracy': wins/n if n else None,
        'wilson_95_iid_diagnostic': wilson(wins, n),
        'day_cluster_bootstrap': day_bootstrap(selected, start, end, seed),
        'note': 'Directional accuracy only. 50% is a descriptive direction benchmark, not a trading break-even threshold.',
    }


def rule_label(row):
    text = row.get('rules_primary', '').lower()
    if 'at least' in text or 'greater than or equal' in text:
        return 'at_least'
    if 'above' in text or 'greater than' in text:
        return 'strictly_greater'
    return 'unclassified'


def distribution(values):
    if not values:
        return None
    return {
        'n': len(values),
        'min': min(values),
        'p01': float(np.quantile(values, .01)),
        'median': float(np.median(values)),
        'p99': float(np.quantile(values, .99)),
        'max': max(values),
    }


def main():
    path = ROOT / 'data' / 'settled_markets.csv'
    with path.open(newline='') as handle:
        raw = list(csv.DictReader(handle))
    diagnostics = Counter()
    ticker_rows = {}
    for row in raw:
        ticker = row['ticker']
        if ticker in ticker_rows:
            diagnostics['duplicate_ticker_rows'] += 1
            if ticker_rows[ticker] != row:
                raise RuntimeError(f'Conflicting duplicate ticker: {ticker}')
            continue
        ticker_rows[ticker] = row
    rows = []
    for row in ticker_rows.values():
        row = dict(row)
        row['close'] = parse_time(row.get('close_time'))
        row['open'] = parse_time(row.get('open_time'))
        row['settlement'] = parse_time(row.get('settlement_ts'))
        row['floor'] = parse_number(row.get('floor_strike'))
        row['expiration'] = parse_number(row.get('expiration_value'))
        if row['close'] is None:
            diagnostics['missing_or_invalid_close'] += 1
            continue
        if not START <= row['close'] < END:
            diagnostics['outside_study'] += 1
            continue
        if row.get('result') not in ('yes', 'no'):
            diagnostics['invalid_result'] += 1
            continue
        if row['open'] is None:
            diagnostics['missing_or_invalid_open'] += 1
        row['standard_duration'] = row['open'] is not None and row['close']-row['open'] == INTERVAL
        if not row['standard_duration']:
            diagnostics['non_15m_duration'] += 1
        if row['settlement'] is None:
            diagnostics['missing_or_invalid_settlement_timestamp'] += 1
        rows.append(row)
    rows.sort(key=lambda r: (r['close'], r['ticker']))
    closes = Counter(r['close'] for r in rows)
    duplicate_closes = {c:n for c,n in closes.items() if n > 1}
    unique_times = sorted(closes)
    expected = [START + n*INTERVAL for n in range(int((END-START)/INTERVAL))]
    expected_set = set(expected)
    actual = set(unique_times)
    missing = [t for t in expected if t not in actual]
    non_grid = [t for t in actual if t not in expected_set]
    gaps = [{'previous_close':a.isoformat(), 'next_close':b.isoformat(),
             'seconds_between':(b-a).total_seconds(),
             'missing_15m_slots_between':int((b-a)/INTERVAL)-1}
            for a,b in zip(unique_times, unique_times[1:]) if b-a > INTERVAL]

    mismatch = []
    comparator_disagreement = []
    price_outliers = []
    unavailable_numeric = []
    ties = []
    ratio_outliers = []
    rule_types = Counter()
    secondary_types = Counter()
    monthly = defaultdict(lambda: {'rows':0,'yes':0,'no':0,'non_15m':0})
    floor_values, expiration_values, ratios, settlement_lags = [], [], [], []
    known_comparators = {'greater_or_equal','greater','less_or_equal','less'}
    comparable = 0
    for row in rows:
        month = row['close'].strftime('%Y-%m')
        monthly[month]['rows'] += 1
        monthly[month][row['result']] += 1
        monthly[month]['non_15m'] += int(not row['standard_duration'])
        kind, label = row.get('strike_type', ''), rule_label(row)
        rule_types[(kind,label)] += 1
        secondary_types[row.get('rules_secondary','')] += 1
        if (kind == 'greater' and label == 'at_least') or (kind == 'greater_or_equal' and label == 'strictly_greater'):
            comparator_disagreement.append(row['ticker'])
        a,b = row['floor'],row['expiration']
        if a is None or b is None:
            unavailable_numeric.append(row['ticker'])
        else:
            floor_values.append(float(a)); expiration_values.append(float(b))
            if not (Decimal('500') <= a <= Decimal('2000000') and Decimal('500') <= b <= Decimal('2000000')):
                price_outliers.append({'ticker':row['ticker'],'floor_strike':str(a),'expiration_value':str(b)})
            if a != 0:
                ratio = float(b/a); ratios.append(ratio)
                if not .5 <= ratio <= 2:
                    ratio_outliers.append({'ticker':row['ticker'],'expiration_to_strike_ratio':ratio})
            if a == b:
                ties.append({'ticker':row['ticker'],'result':row['result'],'strike_type':kind,'value':str(a)})
            if kind in known_comparators:
                comparable += 1
                observed = {'greater_or_equal':b>=a,'greater':b>a,'less_or_equal':b<=a,'less':b<a}[kind]
                if (row['result'] == 'yes') != observed:
                    mismatch.append({'ticker':row['ticker'],'result':row['result'],'strike_type':kind,'floor_strike':str(a),'expiration_value':str(b)})
        if row['settlement'] is not None:
            settlement_lags.append((row['settlement']-row['close']).total_seconds())
    for month, counts in monthly.items():
        counts['yes_fraction'] = counts['yes']/counts['rows']

    # Duplicate close times and irregular durations cannot safely form a regular
    # 15-minute lagged sequence. Exclude them from the diagnostic universe.
    eligible = [r for r in rows if r['standard_duration'] and closes[r['close']] == 1]
    by_close = {r['close']:r for r in eligible}
    configurations = [
        ('always_yes', 0, False),
        ('follow_previous_result', 1, False),
        ('reverse_previous_result', 1, True),
        ('follow_after_three_same_results', 3, False),
        ('reverse_after_three_same_results', 3, True),
    ]
    results = []
    timing_audit = []
    for number,(name,lookback,reverse) in enumerate(configurations):
        accepted, timing_unknown, rejected_late = [], [], []
        rejected_missing_sequence = 0
        candidate_count = 0
        for row in eligible:
            past = [by_close.get(row['close']-j*INTERVAL) for j in range(1,lookback+1)]
            if any(p is None for p in past):
                rejected_missing_sequence += 1
                continue
            if lookback > 1 and len({p['result'] for p in past}) != 1:
                continue
            candidate_count += 1
            prediction = past[0]['result'] if past else 'yes'
            if reverse:
                prediction = 'no' if prediction == 'yes' else 'yes'
            obs = {'close':row['close'], 'ticker':row['ticker'], 'prediction':prediction,
                   'correct':prediction == row['result']}
            decision = row['open'] + timedelta(seconds=DECISION_DELAY_SECONDS)
            if any(p['settlement'] is not None and p['settlement'] > decision for p in past):
                rejected_late.append(obs)
            elif any(p['settlement'] is None for p in past):
                timing_unknown.append(obs)
            else:
                accepted.append(obs)
        timing_audit.append({'strategy':name,'candidate_count':candidate_count,
                             'strict_timing_accepted':len(accepted),
                             'known_late_prior_settlement_rejected':len(rejected_late),
                             'missing_prior_settlement_timestamp':len(timing_unknown),
                             'target_rows_without_contiguous_standard_history':rejected_missing_sequence})
        for period_number,(period,(start,end)) in enumerate(PERIODS.items()):
            summary = summarize(accepted,start,end,SEED+number*100+period_number)
            results.append({'strategy':name,'period':period,'availability':'verified_from_recorded_settlement_timestamps' if lookback else 'no_prior_result_needed',**summary})
            if timing_unknown:
                results.append({'strategy':name,'period':period,'availability':'timing_unverified_extra_diagnostic',
                                **summarize(timing_unknown,start,end,SEED+5000+number*100+period_number)})

    report = {
        'study': {
            'series':'KXBTC15M', 'start_close_inclusive':START.isoformat(),
            'end_close_exclusive':END.isoformat(), 'split':SPLIT.isoformat(),
            'decision_seconds_after_target_open':DECISION_DELAY_SECONDS,
            'source_file':str(path.relative_to(ROOT)),
            'source_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'selected_strategy_family':'Five fixed directional diagnostics; no optimized parameters or five-streak variants.',
            'status':'Retrospective descriptive analysis, including a chronological check. Not untouched confirmatory evidence.',
        },
        'data_audit': {
            'input_csv_rows':len(raw), 'study_rows_after_basic_validation':len(rows),
            'diagnostic_universe_standard_unique_close_rows':len(eligible),
            'validation_counts':dict(diagnostics),
            'expected_15m_grid_slots':len(expected), 'unique_close_times':len(unique_times),
            'missing_grid_slots':len(missing), 'missing_grid_slot_examples':[t.isoformat() for t in missing[:30]],
            'non_grid_close_times':[t.isoformat() for t in sorted(non_grid)],
            'duplicate_close_times':{t.isoformat():n for t,n in duplicate_closes.items()},
            'gap_runs':len(gaps), 'gaps':gaps,
            'monthly_counts':dict(sorted(monthly.items())),
            'strike_and_result_comparable_rows':comparable,
            'strike_result_mismatches':len(mismatch),'strike_result_mismatch_examples':mismatch[:30],
            'missing_numeric_strike_or_expiration':len(unavailable_numeric),
            'ties':len(ties),'tie_examples':ties[:20],
            'metadata_vs_text_comparator_disagreements':len(comparator_disagreement),
            'rule_types':[{'strike_type':k[0],'text_comparator':k[1],'rows':v} for k,v in rule_types.items()],
            'rules_secondary_versions':[{'text':k,'rows':v} for k,v in secondary_types.items()],
            'unit_plausibility': {
                'method':'Broad USD level check 500–2,000,000 and expiration/strike ratio 0.5–2. These heuristics detect gross unit problems, not source correctness.',
                'level_flag_count':len(price_outliers),'level_flag_examples':price_outliers[:20],
                'ratio_flag_count':len(ratio_outliers),'ratio_flag_examples':ratio_outliers[:20],
                'floor_strike':distribution(floor_values),'expiration_value':distribution(expiration_values),
                'expiration_to_strike_ratio':distribution(ratios),
            },
            'recorded_settlement_lag_seconds':distribution(settlement_lags),
        },
        'availability_audit':timing_audit,
        'directional_diagnostics':results,
        'limitations':[
            'No executable entry quotes, L2 depth, receipt timestamps, latency, fills, or spread data are present. This analysis cannot establish profitability or an executable edge.',
            'Final floor_strike and expiration_value are audited as settlement metadata only. They are not used as historical decision-time features.',
            'Recorded settlement_ts must precede target open+30s for all referenced outcomes; this is weaker than proof that a real client received the result before its decision.',
            'All lagged targets and referenced windows must have exact 900-second durations and consecutive 900-second closes; duplicate close times are excluded.',
            'Wilson intervals assume independent observations and are only diagnostics. Day-cluster bootstrap preserves within-day dependence, not arbitrary cross-day dependence.',
            'Five strategies and multiple periods are inspected. Intervals are unadjusted for multiple comparisons; chronological checks here are not pristine preregistered validation.',
            'Official outcomes can include exact ties resolving Yes. Win frequency is not a cash-flow break-even probability when contract prices and fees vary.',
            'Missing grid slots can represent unlisted, unavailable, filtered, or nonstandard markets; the CSV alone does not establish their cause.',
        ],
    }
    output = ROOT/'results'
    output.mkdir(exist_ok=True)
    (output/'history_analysis.json').write_text(json.dumps(report,indent=2)+'\n')
    fields=['strategy','period','availability','n','correct','accuracy','wilson_low','wilson_high','day_cluster_low','day_cluster_high']
    with (output/'history_summary.tsv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields,delimiter='\t')
        writer.writeheader()
        for result in results:
            row={key:result[key] for key in fields[:6]}
            wi=result['wilson_95_iid_diagnostic'] or [None,None]
            bs=result['day_cluster_bootstrap']
            ci=bs['percentile_interval'] if bs else [None,None]
            row.update(wilson_low=wi[0],wilson_high=wi[1],day_cluster_low=ci[0],day_cluster_high=ci[1])
            writer.writerow(row)
    print(json.dumps({'rows':len(rows),'eligible':len(eligible),'missing_grid_slots':len(missing),
                      'non_15m_rows':diagnostics['non_15m_duration'],
                      'mismatches':len(mismatch),'ties':len(ties),'rule_types':report['data_audit']['rule_types'],
                      'availability_audit':timing_audit,
                      'summary':[{k:r[k] for k in ['strategy','period','n','correct','accuracy']} for r in results]},indent=2))


if __name__ == '__main__':
    main()
