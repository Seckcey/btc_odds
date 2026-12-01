# Active data map: Kalshi Bitcoin 15-minute only

Scope revised November 30, 2026 (America/Los_Angeles). This document replaces the earlier broad source plan preserved in `archive/DATA_SOURCES.before_scope_change.md`. Follow `SINGLE_MARKET_3PCT_PROTOCOL.md` and `CODEX_HANDOFF.txt`. **No outside exchange feeds or cross-exchange discovery are part of the active system.**

## Collection order

First establish the Kalshi-only public recorder and durable storage on the development server. Then add authenticated, read-only Kalshi WebSockets for order books, trades, and BRTI. Test actual feed availability and historical entitlements; do not assume credentials or access exist. No persistent server service or authenticated stream has been deployed by this package.

| Allowed source | Use and access | Limits to preserve |
| --- | --- | --- |
| KXBTC15M definitions and results | Public recent/historical REST: strike, rule text, window times, final result/value | Current final metadata does not prove when a client knew a field; preserve live versions and receipt times. |
| KXBTC15M public trades | Executed prices, quantities, taker direction, trade IDs and timestamps; REST history and authenticated live stream | Anonymous aggregate tape; trade IDs are not trader identities. Deduplicate and distinguish off-book activity when indicated. |
| KXBTC15M books | Public current snapshots; authenticated snapshot/delta stream | No documented historical L2 archive in these endpoints. Record prospectively, recover sequence gaps, derive complementary asks correctly, and preserve full depth. |
| BRTI delivered through Kalshi | Exact settlement context, reference ticks and averaging fields | Authenticated stream; historical REST passthrough requires appropriate entitlement. Trailing and quarter-hour averages have different boundaries. Verify comparator, rounding, sample counts, and actual settlement. |
| Own account records, if configured | Member-scoped orders, fills, fees and positions; separate authorized integration | Not other users' private histories. Credentials must remain outside data exports and source control. No private account history is included here. |
| System observations | Decisions, forecast versions, local receipt/send/ack times, gaps, errors, pending commitments and outcomes | Preserve skipped and failed actions; never rewrite earlier feature availability after a late message. |

BRTI is received through Kalshi because it defines the contract; it is not used as an outside exchange-arbitrage feed. The 5Hz BRTI channel has different fields from the roughly 1Hz average-bearing channel. Do not assume more ticks change the official settlement sampler.

## Public activity versus private histories

The documented public trade tape does not expose a stable account/trader ID or the owners of aggregated resting orders. A public aggressor direction does not fully describe a participant's opening, closing, or hedging intent. Do not infer identities or complete histories from those prints.

Kalshi Social can display voluntarily shared positions/statistics, but no supported bulk complete-history interface or guaranteed latency was established in this research. It is not a required or active model feed. Do not scrape private profiles, bypass sharing settings, or retroactively select today's leaderboard winners as if their future success had been known earlier. The core project studies the accessible market itself.

## Data already present

- 33,252 unique settled records retrieved from recent and historical public endpoints.
- 23,087 audited study markets with UTC close timestamps from April 1 inclusive to December 1 exclusive, 2026.
- 664 markets closing November 24–30 UTC with 9,960 one-minute bid/ask/trade-path observations.
- A stopped, 25-second public access sample with two successful Kalshi books and two retained timeout errors. Before the scope change it also recorded two labeled Coinbase proxy observations; those immutable rows are historical provenance only. They are excluded from active Kalshi-only model inputs.

These files are not eight months of order-book events. Minute candles cannot determine exact target/stop ordering, available depth, queue position, or fills. There are 337 theoretical missing quarter-hour slots across 35 gaps, 27 missing numeric strike/value records, and two flagged apparent scale anomalies. Preserve flags and investigate rather than silently imputing favorable outcomes. See the audit outputs for the 483 prior-outcome availability exclusions.

## Required provenance and causal joins

For every source, retain endpoint/channel, instrument/ticker, schema/version, raw payload, source timestamp when provided, local receipt UTC plus monotonic time and session ID, sequence/trade ID, request latency, coverage, revision policy, and access basis. A metadata update time is not a book event time. Separate independently returned HTTP responses; they are not an atomic snapshot.

Use only data already received at the decision time. Mark missing or stale components, recover gaps explicitly, and prevent credentials from reaching logs. Keep Decimal strings for money. Apply the fee schedule/rounding valid for each evaluated trade, not one timeless constant.

## Official references

- [Series](https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M)
- [Historical tiers](https://docs.kalshi.com/getting_started/historical_data)
- [Minute candles](https://docs.kalshi.com/api-reference/market/batch-get-market-candlesticks)
- [Current book](https://docs.kalshi.com/api-reference/market/get-market-orderbook)
- [Book stream](https://docs.kalshi.com/websockets/orderbook-updates)
- [Public trades](https://docs.kalshi.com/websockets/public-trades)
- [BRTI stream](https://docs.kalshi.com/websockets/cfbenchmarks-value)
- [5Hz BRTI](https://docs.kalshi.com/websockets/cfbenchmarks-value-5hz)
- [BRTI history/access](https://docs.kalshi.com/cfbenchmarks/rest-passthrough)
- [Crypto mechanics](https://help.kalshi.com/en/articles/13823838-crypto-markets)
- [Fees](https://kalshi.com/docs/kalshi-fee-schedule.pdf)
- [Fee rounding](https://docs.kalshi.com/getting_started/fee_rounding)
- [Social visibility](https://help.kalshi.com/en/articles/13823809-how-does-the-kalshi-social-leaderboard-work)

This is private research. Provider terms still govern data access, retention, and redistribution; nothing here turns the recorded data into an unrestricted resale feed.
