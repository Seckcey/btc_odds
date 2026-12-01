# Research Package Provenance Import

- Source archive: `Kalshi_Bitcoin_Research.zip` (4,074,699 bytes)
- Extracted destination: `research/kalshi_research/`
- Manifest verified: `research/kalshi_research/PACKAGE_MANIFEST.json` — **31 / 31 files** verified against exact `size_bytes` and `sha256`.
- Scope date: `2026-11-30` (`America/Los_Angeles`).

## Summary of Imported Artifacts & Recorded Provenance

1. **Settled market metadata (`markets.jsonl.gz`, `historical_markets.jsonl.gz`, `settled_markets.csv`)**:
   - Total unique settled market records across current and historical endpoints: `33,252`.
   - Audited study window (`2026-04-01T00:00:00Z` inclusive to `2026-12-01T00:00:00Z` exclusive): `23,087` markets vs `23,424` expected 15-minute slots (`337` missing slots across `35` gap runs).
   - Preserved anomalies (flagged without silent correction): `27` records lacking numeric `floor_strike` / `expiration_value`, `2` apparent 10,000x strike scale outliers (`KXBTC15M-26APR131115-15` and `KXBTC15M-26APR131130-30`), and `1` comparator/result mismatch (`KXBTC15M-26APR131115-15`, driven by its apparent 10,000x strike scale anomaly).
   - **Important limitation**: Settled metadata does NOT constitute an order-book archive or prove executable fills.

2. **Recent minute candles (`recent_minute_paths.jsonl.gz`)**:
   - `664` markets closing `2026-11-24T00:00:00Z`–`2026-12-01T00:00:00Z` (`9,960` in-window 1-minute observations).
   - **Important limitation**: Marked `minute_candles_descriptive` (non-executable). Minute OHLC candles do not prove intraminute ordering, available depth, queue priority, or 3% target fills.

3. **Bounded public quote sample (`results/live_sample/observations.jsonl`)**:
   - `25`-second bounded sample (`3` polls, `2` valid books, `2` timeout errors).
   - Contains `3` legacy `coinbase_proxy_request` observation entries (`2` HTTP 200 responses and `1` timeout error) from prior to the November 30, 2026 scope revision. Those rows are retained in raw provenance only and **explicitly excluded** by the importer and active Kalshi-only strategy.

4. **Superseded documents (`archive/`)**:
   - `archive/README.before_scope_change.md`, `archive/RESEARCH_DESIGN.before_scope_change.md`, and `archive/DATA_SOURCES.before_scope_change.md` are retained strictly as historical context and superseded by the Kalshi-only `KXBTC15M` + fixed 3% net target protocol.
