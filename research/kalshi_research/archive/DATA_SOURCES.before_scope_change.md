# BTC 15-minute research: data sources and trader-level limits

Verified against official documentation on November 30, 2026 (America/Los_Angeles).
This is a source and integration plan. Apart from the bounded public REST sample
in `results/live_sample`, these additional streams have not been connected or
recorded by this package. No private account or other person's profile was accessed.

## What can we know about other traders?

The documented Kalshi public trade tape identifies a **trade**, not a person.
Its REST and WebSocket schemas expose the market, prices, contract quantity,
time, trade ID, block-trade flag, and taker direction. They do not expose a
stable account/trader ID. `trade_id` is not `user_id`. A public YES-direction
trade can mean buying YES or selling NO; it does not establish whether someone
opened, reduced, or hedged a position. The aggregated order book also does not
identify the owners of its resting quantities. [K1][K2][K3]

Private fill/position/history endpoints are scoped to the authenticated member.
They can provide Frankie's own execution history after explicitly authorized
account integration; they are not a query interface for everyone else's
private history. The private fill channel includes own order identifiers and
fees, which the anonymous public tape cannot supply for another user. [K4]

There is a separate, useful but incomplete **Kalshi Social** layer. Official
help confirms that users can expose their stats and positions to Everyone,
restrict them to an Inner Circle, or hide them. Public positions may appear on
profiles, market-page top-position lists, alongside nicknames in recent trades,
and in follower alerts. Leaderboards select public top-ranked accounts, include
mark-to-market open positions, and can lag actual trades. [K5][K6]

**Access gap:** no supported bulk public social/profile-history endpoint or
guaranteed social update latency was located in the current official Trade API
documentation. The existence of a visible profile does not establish an API,
complete history, permitted bulk collection, or ability to join every public
tape trade to a person. Before making this a model input, establish an authorized
source and record its coverage and delay. Do not infer identities behind
anonymous tape rows or bypass a profile's sharing setting.

For an authorized, voluntarily public social feed, retain provider-supplied
handle/ID only when actually supplied, public signal time, first-observed time,
market, direction, visible quantity, and visibility/missingness. Evaluate the
signal at the price available **after we received it**. Measure prior performance
only using information already available then. Today's leaderboard winners
cannot be retroactively selected as if we knew them six months ago.

## Core Kalshi streams

| Feed | Confirmed information | History / live access | Timing, quality, and rights limits |
|---|---|---|---|
| Market definitions and settlement | Official strike, full rules, window times, final result and expiration value | Public REST; both live and historical tiers | Final historical metadata does not prove when the opening strike first became available. Preserve live metadata changes and receipt times. [K7] |
| Public trade tape | Anonymous executed prices, sizes, taker direction and timestamps | Public REST history; authenticated WebSocket session for live `trade` | No stable trader identity or full user history. Exclude or separately model off-book trades. Deduplicate by trade ID. [K1][K2] |
| Order-book snapshots/deltas | Aggregated YES and NO bid depth; derive asks from opposite bids | Public REST current snapshot; authenticated live `orderbook_delta` | Historical endpoints do not provide a documented L2 replay. Record prospectively, recover sequence gaps, and model queue/fill uncertainty. [K3][K8] |
| CF Benchmarks BRTI | Settlement reference ticks and averaging helpers | Authenticated Kalshi WebSocket; historical REST passthrough needs account entitlement | Roughly 1 Hz reference channel; 5 Hz sibling exists. Trailing average and quarter-hour final-minute helper have different boundary semantics. Validate against actual settlement. [K9][K10] |
| Own execution records | Actual fills, fees, orders and positions | Authorized member-scoped REST/WS; historical counterparts | Needed to estimate actual fill costs later. Not included in this public-only package. [K4] |
| Opt-in Social signals | Publicly shared positions, statistics, nicknames and follower notifications | UI features confirmed; bulk API/retention/access not established | Selected population, changing visibility, publication delays, unrealized P&L, incomplete history. Optional research feature until access and quality are verified. [K5][K6] |

Kalshi's Developer Agreement limits collected API data to facilitating the
member's own trading and requires written authorization before redistribution.
This package's research purpose is personal; a resale feed or service for other
traders would need separate review of the applicable permissions. [K11]

## Four external BTC source families

These sources provide complementary measurements, not four independent votes
about the same outcome. None is a substitute for the contract's BRTI benchmark.
Public technical access does not grant unrestricted redistribution rights;
retain source attribution, honor limits and applicable terms, and confirm access
from the intended deployment location before making a feed mandatory.

| Source / priority | Useful BTC data | Confirmed public access | Frequency, historical gaps, and implementation limits |
|---|---|---|---|
| **Coinbase Exchange — first** | BTC-USD trades, best quotes, depth, aggressive flow, spread and basis to BRTI | Unauthenticated `wss://ws-feed.exchange.coinbase.com`; documented `level2_batch`, `matches`, `heartbeat`; public REST ticker/trades | `level2_batch` delivers 50 ms batches. `matches` can drop messages; use heartbeat trade IDs and REST recovery. Keep event time and receipt time. An order ID identifies an order, not its owner's entire trading history. [E1][E2] |
| **Kraken Spot — first** | Independent BTC/USD trades and L2 depth; cross-venue disagreement and breadth | Public WebSocket v2 `book` and `trade`, at `wss://ws.kraken.com/v2` | Event-driven updates. Book snapshots include checksum information; trades can be batched, and one message is not necessarily one taker order. Record raw events prospectively; live WebSockets do not give historical books. [E3][E4] |
| **Deribit — second** | BTC perpetual funding/basis, option implied-volatility surface, public trade liquidation flags | Documented public REST/WS market-data methods; deployment access still to be verified | **As of November 10, 2026, public open interest is delayed eight hours.** Do not treat it as current crowding. Large eligible Block RFQ trades can be published late; preserve publication versus execution time. Option IV is useful context, not a ready-made physical 15-minute probability. [E5][E6][E7] |
| **Bybit derivatives — optional, access dependent** | BTC perpetual funding, open interest, mark/index basis, liquidation flow | Documented public `tickers.BTCUSDT` and `allLiquidation.BTCUSDT`; REST funding/OI history | Futures ticker publication at 100 ms; all-liquidation stream at 500 ms. OI history supports 5-minute and larger intervals; funding interval varies by symbol. **Official errors list a U.S. IP as a reason for HTTP 403.** No access has been attempted or established; do not make this a core dependency or route around a restriction. [E8][E9][E10][E11] |

Bybit's liquidation `S` field denotes the liquidated **position side**, and its
`p` field is a **bankruptcy price**. Do not confuse these with a normal trade's
aggressor side or executed price. Deribit's liquidation flag instead identifies
whether maker, taker, or both were liquidated. Normalize each venue's semantics
before constructing a combined indicator. [E7][E8]

Funding and open interest are context features. They do not identify the future
direction of the next 15-minute contract by themselves. Price units, contract
units, USD versus USDT quotes, observation frequency, and publication delays
must be normalized before joining feeds.

## How multiple models should use these streams

Proposed specialist models:

1. **Settlement model:** conditional distribution of the exact terminal BRTI
   average, including the already observed part of the final minute.
2. **Path-analogy model:** compare the current partial window with genuinely
   earlier comparable paths, conditional on time remaining and volatility.
3. **Order-flow model:** recent signed trades, depth changes, spread, cross-venue
   dislocations and liquidity resilience.
4. **Regime model:** volatility, funding/basis, appropriately delayed OI,
   liquidation pressure and scheduled-event context.
5. **Optional public-signal model:** only verified authorized Social information,
   with actual observation delays and visibility gaps.

The coordinator should combine calibrated probabilities using weights learned
on chronological validation data. It should account for correlated models,
missing feeds and uncertainty. Three models using the same price trend are not
three independent confirmations. A language model can summarize diagnostics and
help review hypotheses; numerical feature calculation, timing, position limits,
and decisions should remain reproducible.

Every observation needs `source_event_time`, `provider_publication_time` when
available, `received_at`, source identity, raw payload, schema version and quality
flags. Backtests may only use information available by the simulated decision
time. In particular, an eight-hour-delayed statistic must not be moved backward
onto its underlying economic timestamp.

Admit a new feed or model only if an ablation test shows incremental improvement
after realistic fees, fills and delays on untouched later data. Log rejected
experiments too. More recorded data is useful for research; more production
features are helpful only when their additional information survives validation.

## Official sources

- [K1 — Kalshi public REST trades schema](https://docs.kalshi.com/api-reference/market/get-trades)
- [K2 — Kalshi public trade WebSocket schema](https://docs.kalshi.com/websockets/public-trades)
- [K3 — Kalshi order-book responses](https://docs.kalshi.com/getting_started/orderbook_responses)
- [K4 — Kalshi member fills](https://docs.kalshi.com/api-reference/portfolio/get-fills) and [private fill stream](https://docs.kalshi.com/websockets/user-fills)
- [K5 — Kalshi Social leaderboard and sharing settings](https://help.kalshi.com/en/articles/13823809-how-does-the-kalshi-social-leaderboard-work)
- [K6 — Kalshi Social Inner Circle](https://help.kalshi.com/en/articles/14894380-what-is-inner-circle-on-kalshi-social)
- [K7 — Kalshi historical data](https://docs.kalshi.com/getting_started/historical_data)
- [K8 — Kalshi order-book stream and sequence recovery](https://docs.kalshi.com/websockets/orderbook-updates)
- [K9 — Kalshi CF Benchmarks value feed](https://docs.kalshi.com/websockets/cfbenchmarks-value)
- [K10 — CF Benchmarks REST passthrough access](https://docs.kalshi.com/cfbenchmarks/rest-passthrough)
- [K11 — Kalshi Developer Agreement](https://kalshi-public-docs.s3.amazonaws.com/Kalshi-Developer-Agreement.pdf)
- [E1 — Coinbase Exchange public WebSocket overview](https://docs.cdp.coinbase.com/exchange/websocket-feed/overview)
- [E2 — Coinbase channels, batching, timestamps and dropped-message recovery](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels)
- [E3 — Kraken public trades](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/trade)
- [E4 — Kraken public L2 book](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book)
- [E5 — Deribit market summary and eight-hour OI delay](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_instrument)
- [E6 — Deribit November 10, 2026 changes](https://support.deribit.com/hc/en-us/articles/40275495462301-10-November-2026)
- [E7 — Deribit public trades and liquidation/publication flags](https://docs.deribit.com/api-reference/market-data/public-get_last_trades_by_instrument) and [ticker/IV fields](https://docs.deribit.com/api-reference/market-data/public-ticker)
- [E8 — Bybit all-liquidation stream](https://bybit-exchange.github.io/docs/v5/websocket/public/all-liquidation)
- [E9 — Bybit ticker fields](https://bybit-exchange.github.io/docs/v5/websocket/public/ticker)
- [E10 — Bybit open-interest history](https://bybit-exchange.github.io/docs/v5/market/open-interest) and [funding history](https://bybit-exchange.github.io/docs/v5/market/history-fund-rate)
- [E11 — Bybit documented access errors](https://bybit-exchange.github.io/docs/v5/error) and [public endpoints](https://bybit-exchange.github.io/docs/v5/ws/connect)
