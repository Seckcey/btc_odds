# Bitcoin 15-minute market research

Prepared for Frankie, November 30, 2026 (America/Los_Angeles).

## Research objective

Study the full path inside each Kalshi KXBTC15M window. At each decision time,
compare waiting, entering, adding, holding, reducing, and exiting, including
exits at a loss. Use current Bitcoin and Kalshi market information, comparable
historical path prefixes, volatility, order flow, execution costs, and existing
inventory. Preserve winners, losers, skipped opportunities, unavailable data,
and unsuccessful executions. A coordinator should combine distinct calibrated
quantitative models, with independent exposure and data-quality checks.

This package is an initial research foundation. It does not contain a fitted,
validated profitable strategy, a production WebSocket recorder, or an order
execution system. No continuous service remains running. Its brief public-data
collection session stopped after 25 seconds.

## Actual work completed

1. Retrieved 33,252 unique settled market records across live and historical
   public Kalshi endpoints, preserving original response pages and provenance.
2. Selected and audited **23,087** settled markets with UTC close timestamps
   from April 1, 2026 inclusive through December 1, 2026 exclusive.
3. Retrieved actual one-minute bid/ask and trade-price paths for **664** markets
   closing November 24–30 UTC: **9,960** within-window minute observations.
   All 664 requested markets returned 15 within-window candles. This is a
   seven-day sample of paths, not eight months of order-book history.
4. Ran five simple directional diagnostics with a chronological April–September
   versus October–November comparison, strict continuity and recorded outcome
   availability checks, Wilson intervals, and whole-day bootstrap intervals.
5. Calculated fee-inclusive expected values, sample-size illustrations, and
   entry/add/hold/reduce/exit comparisons using Decimal cash accounting.
6. Implemented a discrete Gaussian conditional-final-average diagnostic and
   tested its covariance, tie, drift, partial-average and volatility behavior.
7. Built and ran a bounded public REST recorder that captured actual Kalshi
   books and explicitly labeled Coinbase BTC-USD proxy observations.

## Principal findings

### The economic target

For a $1 winning payout, buying and holding one contract has expected profit
`p - ask - buying fee`, using a probability estimate that must be calibrated.
Selling an existing contract has immediate net proceeds `bid - selling fee`.
Compare those proceeds with the expected future value of holding; initial
purchase cost remains in total P&L but cancels from the simple marginal
hold-versus-sell comparison. A dynamic policy must additionally value future
information and future trading opportunities, as well as inventory and risk.

For 100 contracts in one direct-member taker fill at 55 cents under the current
standard multiplier-one fee model, all-in cost is $56.7325. A true 60% win
probability therefore gives $3.2675 expected profit on that order. At a
60-cent entry, a 60% win probability loses money after fees. This is arithmetic,
not an achieved return or a claim about the probability of any real trade.

### Retrospective directional diagnostics

These checks concern final outcomes only. They are secondary diagnostics,
not the proposed full intrawindow strategy or an executable backtest.

| Rule | Apr–Sep accuracy | Oct–Nov accuracy | Oct–Nov cases |
|---|---:|---:|---:|
| Always YES | 49.812% | 48.375% | 5,784 |
| Follow previous result | 48.691% | 49.028% | 5,762 |
| Reverse previous result | 51.309% | 50.972% | 5,762 |
| Follow after three matching results | 47.573% | 46.429% | 1,344 |
| Reverse after three matching results | 52.427% | 53.571% | 1,344 |

Three matching results means the latest three prior outcomes match, including
longer runs. Each referenced window had to be exactly consecutive and its
recorded settlement had to occur by the target window's opening plus 30
seconds. Recorded settlement time is weaker evidence than client receipt time.

The October–November reverse-after-three whole-day bootstrap 95% interval is
**50.540%–56.662%**. This does not establish profitability at available quotes.
No entry quotes, depth, fees, or real fills were used in these directional
diagnostics. The later period is a retrospective chronological check, not an
untouched prospective validation period. The five inspected rules also entail
multiple-comparison uncertainty.

### Data quality matters

- 337 theoretical quarter-hour grid slots are absent, across 35 gaps. The data
  alone does not establish why they are absent.
- 27 records lack a numeric strike or expiration value.
- Two records have apparent strike scale errors of roughly 10,000×; they are
  flagged without silently correcting them.
- 483 prior-outcome candidates were excluded because the preceding outcome
  had not yet officially settled by the defined opening-plus-30-second decision.
- Current final metadata is not treated as proof of what was observable at an
  earlier decision time.

### Realtime access check

The short REST sample collected two successful Kalshi books and two Coinbase
proxy observations. It also retained two timeout errors at the duration limit.
Median HTTP latency was about **3.56 seconds**, and poll gaps were roughly
**7.6–11.6 seconds**. These measurements describe this sample/environment, not
Kalshi exchange latency or another deployment. They show why a streaming
recorder with source and receipt timestamps is needed before evaluating fast
signals. Coinbase is not the contract's BRTI settlement benchmark.

## Contents and reproduction

| File | Purpose |
|---|---|
| `RESEARCH_DESIGN.md` | Intrawindow policy, coordinated models, features, validation and staged implementation |
| `DATA_SOURCES.md` | Available and conditional streams; public trade data versus opt-in social information |
| `download_history.py` | Public GET-only historical market retrieval; fixed study dates |
| `download_minute_paths.py` | Public GET-only seven-day minute-path sample |
| `analyze_history.py` | Full outcome audit and five diagnostic rules |
| `candidate_model.py` | Discrete average probability under explicit Gaussian assumptions |
| `action_values.py` | Fee-aware buy/sell/hold/add/reduce arithmetic, with hypothetical examples |
| `collect_public_quotes.py` | Bounded public snapshot recorder; no orders or model decisions |
| `math/quant_checks.py` | Fees, probability intervals, sample sizes and hypothetical payoff distributions |
| `data/` | Original compressed responses, selected records and provenance |
| `results/` | Actual audit outputs, hypothetical action examples and stopped live sample |

The downloader, action arithmetic, probability diagnostic, and public recorder
use Python's standard library. Historical bootstrap analysis needs NumPy;
the extended mathematical calculations need NumPy and SciPy.

Run existing-data analysis without making network requests:

```bash
python analyze_history.py
python candidate_model.py --self-test
python action_values.py
python math/quant_checks.py
```

To repeat the public data backfill (the API can later revise or archive data):

```bash
python download_history.py
python download_minute_paths.py
```

To take another bounded sample in a new output directory:

```bash
python collect_public_quotes.py --duration 25 --interval 2 --coinbase-proxy --output results/new_sample
```

The interval is a minimum scheduling interval, not a guarantee of that cadence.
Request latency can make the true polling interval much longer. The script
does not overwrite an existing sample. There are no credentials in this package.

## Next engineering milestone

Deploy an authenticated, read-only Kalshi order-book/trade/BRTI streaming
recorder on an always-on host, subject to the account's feed access. Record
exchange time, receipt time, sequence gaps, fees, rules and target availability.
Add one or two BTC spot feeds, then evaluate whether additional derivatives or
public social streams improve forward results. Replay complete windows with
realistic delay, depth, partial fills and costs before any strategy claims.

Historical minute OHLC cannot reconstruct the sequence of all intraminute
events, executable depth, or queue position. The eight-month outcome sample
and seven-day minute-path sample are useful starting data, not a substitute
for prospective streaming data.

## Primary references

- Market series: https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M
- Contract mechanics: https://help.kalshi.com/en/articles/13823838-crypto-markets
- Contract terms: https://assets.kalshi.com/contract_terms/CRYPTO.pdf
- Fees: https://kalshi.com/docs/kalshi-fee-schedule.pdf
- Current rounding: https://docs.kalshi.com/getting_started/fee_rounding
- Historical API: https://docs.kalshi.com/getting_started/historical_data
- Minute paths: https://docs.kalshi.com/api-reference/market/batch-get-market-candlesticks
- Book stream: https://docs.kalshi.com/websockets/orderbook-updates
- BRTI stream: https://docs.kalshi.com/websockets/cfbenchmarks-value
- BRTI history/access: https://docs.kalshi.com/cfbenchmarks/rest-passthrough
- Public tape: https://docs.kalshi.com/websockets/public-trades
- Opt-in social visibility: https://help.kalshi.com/en/articles/13823809-how-does-the-kalshi-social-leaderboard-work
- Coinbase ticker: https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-ticker
- Bitcoin microstructure research: https://arxiv.org/abs/2108.09750
- Multiple testing: https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf

The package is intended for the user's private research. Source-data access,
retention and redistribution remain governed by the applicable provider terms.
