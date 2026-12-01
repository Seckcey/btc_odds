# Kalshi Bitcoin 15-minute research: fixed 3% net target

Prepared for Frankie, November 30, 2026 (America/Los_Angeles).

## Active scope

Specialize in **Kalshi KXBTC15M only**. Continuously evaluate each window and learn from comparable historical path prefixes. Seek an executable **3% net return on the position's committed cash, including purchase fees**, then close the position. Include selling fees, spread, depth, delay, partial fills, and losses. Do not raise the target to chase a larger settlement payout.

Allowed inputs are Kalshi books, trades, metadata/history, outcomes, and the actual BRTI benchmark delivered through Kalshi as settlement context. **No outside exchange feeds or cross-exchange price discovery are active.** Earlier broader recommendations are preserved in `archive/` for provenance and are superseded.

The full intended policy can **WAIT, ENTER, ADD, HOLD, REDUCE, or EXIT**, including exits at a loss and zero-to-many completed positions when fresh opportunities justify them. There is no trade quota. Many evaluations, contracts, or partial fills are not many independent bets. Additional entries and reentry need predefined accounting, cumulative exposure limits, and fresh qualifying states. A one-entry, fixed-position baseline is an experimental control, not a permanent product limit.

## Status

This package contains data, audits, mathematical diagnostics, and a bounded public recorder. **No profitable model is validated, no server deployment has occurred, and no continuous collection service or live trading bot is running.** The existing live-access sample ended after 25 seconds. No credentials or private account histories are included.

Start with `CODEX_HANDOFF.txt` for the development-server continuation task and `SINGLE_MARKET_3PCT_PROTOCOL.md` for the current strategy definition. `RESEARCH_DESIGN.md` maps the research stages; `DATA_SOURCES.md` defines the allowed data pipeline.

## Work actually completed

| Evidence | Count and scope |
| --- | --- |
| Unique settled metadata retrieved | 33,252 records from recent and historical public Kalshi endpoints |
| Audited study subset | 23,087 markets closing April 1 inclusive through December 1 exclusive, 2026 UTC |
| Within-window minute-path sample | 664 markets closing November 24–30 UTC; 9,960 observations, 15 candles for each requested market |
| Directional diagnostics | Five simple rules, compared chronologically across April–September and October–November |
| Data gaps | 337 theoretical quarter-hour slots absent across 35 gaps; causes not established |
| Metadata defects | 27 records without numeric strike/expiration value; two apparent strike-scale errors flagged without silent correction |
| Availability exclusions | 483 prior-outcome candidates excluded because the prior outcome had not settled by the specified decision time |
| Bounded access sample | Two successful Kalshi books; stopped after 25 seconds; two timeout errors retained |

The eight-month subset is **settled metadata, not eight months of historical order books**. The seven-day minute-path sample lacks intraminute event ordering, executable depth, and queue position. It cannot prove whether a 3% target would have filled before a loss boundary.

The best-looking simple later-period directional diagnostic, reversing after three matching prior outcomes, was 53.571% over 1,344 cases; its whole-day bootstrap interval was 50.540%–56.662%. This was a retrospective check of final direction, without entry prices, depth, fees, or fills. It does **not** establish the current target-before-loss strategy or an executable edge. All five inspected rules and their limitations remain in `results/`.

The original access sample also contains two explicitly labeled Coinbase proxy observations from before the scope change. Those immutable records are historical provenance only; the active collector is Kalshi-only. Sample median HTTP latency was about 3.56 seconds, describing this environment and sample, not exchange latency. These observations are not synchronized BRTI data or a fast-signal validation.

## Core economic checks

A target exit needs net liquidation proceeds of at least `1.03 * original all-in position cost`, using depth for the full remaining quantity and accounting for any proceeds already realized. `profit_target.py` implements diagnostic fee-inclusive threshold arithmetic. A 50-cent entry followed by a 55-cent exit can still miss 3% net after both fees.

A fresh entry may already have more than 3% liquidation drag from fees and spread. A symmetric +3% target / −3% stop can therefore be invalid. Loss/time rules must be registered after a friction audit, and never loosened to hide a losing trade. A 60% hit rate alone is not sufficient; average losses, timeouts, and tail losses determine expectancy.

## Files

| File | Role |
| --- | --- |
| `CODEX_HANDOFF.txt` | Copy/paste continuation instructions for the development server |
| `SINGLE_MARKET_3PCT_PROTOCOL.md` | Controlling strategy scope, target accounting, and first-passage test |
| `RESEARCH_DESIGN.md` / `DATA_SOURCES.md` | Current implementation and allowed-source maps |
| `profit_target.py` | Fixed 3%-net threshold arithmetic; no orders |
| `action_values.py` | Buy/sell/add/reduce cash-flow diagnostics |
| `candidate_model.py` | Uncalibrated Gaussian settlement-average context model |
| `collect_public_quotes.py` | Bounded, public, Kalshi-only snapshot recorder |
| `download_history.py` / `download_minute_paths.py` | Public history and minute-path retrieval |
| `analyze_history.py` / `math/quant_checks.py` | Audits and reproducible mathematical diagnostics |
| `data/` / `results/` | Original data, provenance, audit outputs, and stopped sample |
| `archive/` | Superseded documents; historical notes, not active requirements |

## Reproduce and continue

From this directory, run local diagnostics:

```bash
python candidate_model.py --self-test
python profit_target.py
python action_values.py
python analyze_history.py
python math/quant_checks.py
```

The historical bootstrap and extended mathematics require the dependencies in `requirements.txt`; the recorder and basic cash/probability diagnostics use Python's standard library.

Take a bounded **Kalshi-only** public sample into a new directory:

```bash
python collect_public_quotes.py --duration 60 --interval 2 --output results/new_kalshi_sample
```

The interval is a minimum scheduling interval, not guaranteed cadence. The recorder will not overwrite an existing sample. This command is a short acquisition check, not a persistent service.

On the development server, first establish a durable public collector with visible health and stored provenance. Then add authenticated, read-only Kalshi order-book/trade/BRTI WebSockets, subject to actual account access. BRTI historical passthrough has a separate entitlement requirement. Measure source and receipt times, recover sequence gaps, and validate the exact benchmark windows. Build depth/latency-aware replay before fitting target/loss/timeout models or making performance claims. Follow `CODEX_HANDOFF.txt` for the complete sequence; no real-money execution is implemented here.
