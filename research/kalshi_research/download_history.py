"""Public GET-only Kalshi data retrieval for personal research; no account or order API.

Usage: python download_history.py
Writes original API responses compressed, metadata, and a tidy settled-market CSV.
Uses a fixed research cutoff so subsequent new outcomes do not leak into the study.
"""
from __future__ import annotations
import csv, gzip, json, time, urllib.request, urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = 'https://external-api.kalshi.com/trade-api/v2'
START = '2026-04-01T00:00:00Z'
END = '2026-12-01T00:00:00Z'
SERIES = 'KXBTC15M'

def get(path, params=None):
    url = BASE + path + ('?' + urllib.parse.urlencode(params) if params else '')
    for attempt in range(5):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'personal-research/1.0'})
            with urllib.request.urlopen(request, timeout=30) as response:
                return url, json.load(response)
        except Exception:
            if attempt == 4: raise
            time.sleep(min(2 ** attempt, 8))

def run():
    (ROOT / 'data').mkdir(parents=True, exist_ok=True)
    metadata = {'fetched_at_utc': datetime.now(timezone.utc).isoformat(),
                'series': SERIES, 'start_close_inclusive': START, 'end_close_exclusive': END,
                'description': 'Official settled results. Final metadata is not a historical executable quote or point-in-time feature.',
                'requests': []}
    for path, key in [('/series/' + SERIES, 'series_metadata'), ('/historical/cutoff', 'cutoff'),
                      ('/series/fee_changes', 'fee_changes')]:
        params = {'series_ticker': SERIES, 'show_historical': 'true'} if key == 'fee_changes' else None
        url, payload = get(path, params)
        metadata[key] = payload
        metadata['requests'].append({'url': url, 'kind': key})
    records = {}
    for route in ['/markets', '/historical/markets']:
        params = {'series_ticker': SERIES, 'limit': 1000}
        if route == '/markets': params['status'] = 'settled'
        cursors = set()
        with gzip.open(ROOT / 'data' / (route.strip('/').replace('/', '_') + '.jsonl.gz'), 'wt') as raw:
            for page in range(100):
                url, payload = get(route, params)
                raw.write(json.dumps({'url': url, 'retrieved_at_utc': datetime.now(timezone.utc).isoformat(),
                                      'response': payload}, separators=(',', ':')) + '\n')
                markets = payload.get('markets', [])
                for row in markets:
                    if not row.get('ticker', '').startswith(SERIES + '-'):
                        raise RuntimeError('API series filter failed')
                    if row['ticker'] in records and records[row['ticker']].get('result') != row.get('result'):
                        raise RuntimeError('Conflicting outcomes across archive handoff')
                    records[row['ticker']] = row
                cursor = payload.get('cursor')
                print(json.dumps({'route': route, 'page': page + 1, 'records': len(markets),
                                  'unique_total': len(records),
                                  'oldest': min((r['close_time'] for r in markets), default=None)}), flush=True)
                metadata['requests'].append({'url': url, 'kind': route, 'count': len(markets)})
                if not cursor: break
                if cursor in cursors: raise RuntimeError('Repeated pagination cursor')
                cursors.add(cursor)
                params['cursor'] = cursor
                time.sleep(0.10)
            else: raise RuntimeError('Pagination exceeded 100 pages')
    selected = sorted((r for r in records.values() if START <= r['close_time'] < END
                       and r.get('result') in ['yes', 'no']), key=lambda r: r['close_time'])
    fields = ['ticker', 'open_time', 'close_time', 'settlement_ts', 'result', 'floor_strike',
              'expiration_value', 'strike_type', 'volume_fp', 'price_level_structure',
              'rules_primary', 'rules_secondary']
    with (ROOT / 'data' / 'settled_markets.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader(); writer.writerows(selected)
    metadata['all_unique_rows'] = len(records)
    metadata['selected_rows'] = len(selected)
    metadata['finished_at_utc'] = datetime.now(timezone.utc).isoformat()
    (ROOT / 'data' / 'provenance.json').write_text(json.dumps(metadata, indent=2))
    print(json.dumps({'selected': len(selected), 'first': selected[0]['close_time'], 'last': selected[-1]['close_time']}), flush=True)

if __name__ == '__main__': run()
