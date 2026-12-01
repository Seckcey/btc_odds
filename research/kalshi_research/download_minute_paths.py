"""GET-only backfill of actual Kalshi bid/ask minute paths for seven days.

These are descriptive OHLC observations, not a record of fillable quotes,
queue position, local receipt timing, BRTI ticks, or executable strategy P&L.
Run after download_history.py. Does not require credentials or place orders.
"""
import csv, gzip, json, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from download_history import get

ROOT = Path(__file__).resolve().parent
START = '2026-11-24T00:00:00Z'
END = '2026-12-01T00:00:00Z'

def epoch(s): return int(datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp())

def fetch(batch):
    params = {'market_tickers': ','.join(r['ticker'] for r in batch),
              'start_ts': epoch(batch[0]['open_time']),
              'end_ts': epoch(batch[-1]['close_time']), 'period_interval': 1}
    periods = (params['end_ts'] - params['start_ts']) // 60 * len(batch)
    if periods > 10000: raise ValueError('Batch exceeds documented candlestick period limit')
    url, payload = get('/markets/candlesticks', params)
    return {'url': url, 'retrieved_at_utc': datetime.now(timezone.utc).isoformat(),
            'requested_tickers': [r['ticker'] for r in batch], 'response': payload}

def run():
    rows = list(csv.DictReader((ROOT / 'data' / 'settled_markets.csv').open()))
    rows = sorted((r for r in rows if START <= r['close_time'] < END), key=lambda r:r['close_time'])
    # Group at most 24 consecutive markets, splitting at gaps as needed.
    batches, current = [], []
    for row in rows:
        candidate = current + [row]
        periods = (epoch(row['close_time'])-epoch(candidate[0]['open_time'])) // 60 * len(candidate)
        if current and (len(candidate)>24 or periods>10000):
            batches.append(current); current=[]
        current.append(row)
    if current: batches.append(current)
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {pool.submit(fetch,b):i for i,b in enumerate(batches)}
        for future in as_completed(pending):
            record = future.result()
            results.append((pending[future],record))
            print(json.dumps({'batch':pending[future]+1, 'of':len(batches),
                              'markets_returned':len(record['response'].get('markets',[]))}),flush=True)
    target = ROOT / 'data' / 'recent_minute_paths.jsonl.gz'
    observed = {}
    with gzip.open(target,'wt') as f:
        for i,result in sorted(results):
            f.write(json.dumps(result,separators=(',',':'))+'\n')
            for item in result['response'].get('markets',[]):
                observed[item['market_ticker']] = item.get('candlesticks',[])
    usable=0; count=0
    known={r['ticker']:r for r in rows}
    for ticker,candles in observed.items():
        for c in candles:
            if epoch(known[ticker]['open_time']) < c['end_period_ts'] <= epoch(known[ticker]['close_time']):
                count += 1
                if c['yes_ask'].get('close_dollars') is not None and c['yes_bid'].get('close_dollars') is not None: usable+=1
    summary={'description':'Actual historical minute OHLC bid/ask paths; no intraminute timing/depth or guaranteed fills.',
             'start_close_inclusive':START, 'end_close_exclusive':END,
             'markets_requested':len(rows),'markets_returned':len(observed),
             'markets_with_candles':sum(bool(c) for c in observed.values()),
             'in_window_candles':count,'in_window_bidask_close_observations':usable,
             'missing_tickers':sorted(set(known)-set(observed)), 'source_endpoint':'/markets/candlesticks'}
    (ROOT/'results').mkdir(exist_ok=True)
    (ROOT/'results'/'minute_paths_summary.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)

if __name__=='__main__':run()
