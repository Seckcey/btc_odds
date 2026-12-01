# Active research map: one Kalshi market, fixed 3% net exits

This map supersedes the broader design preserved in `archive/RESEARCH_DESIGN.before_scope_change.md`. The controlling scope is `SINGLE_MARKET_3PCT_PROTOCOL.md`; the development-server task is in `CODEX_HANDOFF.txt`. No profitable model or deployed service is claimed.

## Objective and policy

Study Kalshi KXBTC15M using only its public/private-as-authorized market data and its BRTI reference delivered through Kalshi. No external exchange feeds or cross-venue discovery.

Continuously choose WAIT, ENTER, ADD, HOLD, REDUCE, or EXIT from current information. Target an executable 3% net gain on all-in committed position cash, after complete round-trip costs, then liquidate under the predefined rule. Exits at a loss are legitimate. The loss boundary, maximum holding period, close buffer, inventory limits, and target accounting must be defined before the evaluated trade; do not raise the target to pursue larger gains.

Zero trades is a valid result. Hundreds of evaluations or contracts do not establish hundreds of independent opportunities. The intended full policy allows zero-to-many entries/round trips when justified. First evaluate a fixed-position, one-entry baseline to isolate the mechanism; this is an experimental control, not a permanent limit. Test additions and fresh-setup reentry separately, with aggregate risk and pending-order reconciliation. Never move the goalposts to disguise an unsuccessful original position.

## What is predicted

For each candidate entry, estimate the probability and timing of reaching the **fillable 3%-net exit before a registered loss or time exit**, together with the distribution of loss/timeout returns. Final settlement direction alone is not the objective. Compute target feasibility and normal liquidation drag first using `profit_target.py`; correct arithmetic does not imply target attainability.

Compare historical path prefixes at matched seconds remaining. Features may include Kalshi prices/depth/flow, spread, quote response, past path shape, observed volatility, BRTI distance from the official strike, and the known part of the final averaging minute. Normalize using past information only. Do not use eventual highs/lows, revised future values, or the hindsight-best exit as features.

The Gaussian diagnostic in `candidate_model.py` supplies settlement context only. Its discrete variance accounts for shared future increments; it is neither calibrated target-hit probability nor a trading policy. Verify the actual benchmark sampling, comparator, rounding, and boundary behavior before using it.

## Model and coordinator responsibilities

| Component | Responsibility |
| --- | --- |
| Matched-path model | Earlier comparable states' target/loss/timeout outcomes, with coverage and uncertainty |
| Kalshi book/flow model | Executable-price and liquidity evolution within this market |
| BRTI/volatility context | Benchmark uncertainty, regime/jump flags, final-average state |
| Fill/cost model | Arrival-time depth, quantity, partial fills, both-leg fees, and delay |
| Independent risk/data health | Veto invalid/stale decisions and excess inventory, cash, loss, or pending commitments |
| Deterministic coordinator | Versioned action-value comparison and fixed target enforcement |

Calibrate probabilities and learn combination weights from rolling out-of-sample predictions. Correlated models are not independent votes. Compare action values on a common cash/risk basis, including waiting and the same frozen continuation policy. Positive immediate buy EV does not force entry. Once the fixed target is executable, a forecast of greater upside does not override the exit rule. LLMs can assist offline research and explanations; they are not the per-tick execution authority.

## Evidence and validation

Existing evidence is 33,252 retrieved settled records, a 23,087-market April–November audited subset, and 664 recent windows with 9,960 minute candles. These are not a historical L2 archive. Five retrospective final-direction checks are secondary diagnostics, not proof of a 3%-net policy. Preserve the flagged gaps, missing values, and availability exclusions documented in `README.md` and `results/`.

Record all observed markets, wins, losses, skipped/unfilled actions, partial exits, and missing-data intervals. Use receipt-time as-of joins, immutable raw messages, source provenance, and explicit feature availability. Keep all observations from one market in the same validation group; use chronological folds and day-block uncertainty analysis. Maintain an experiment register and an untouched prospective holdout. Both sides of a round trip pay their actual costs, and target touches require executable size after delay.

Evaluate complete-position net P&L, calibration in the traded region, average/tail losses, timeouts, fees, drawdown, fills, coverage, and concentration. Run ablations on the same evaluation panel before admitting another feature/model. Stress latency, missingness, partial fills, price changes, and less available depth. Do not select a strategy merely because its complexity or best historical curve looks persuasive.

## Six-to-eight-month implementation map

| Stage | Deliverable and gate |
| --- | --- |
| First deployment milestone | Durable Kalshi-only public recorder, auditable storage, health/coverage view; initially paper/research only |
| Authenticated collection | Read-only order-book/trade/BRTI WebSockets, receipt/source times, sequence recovery, verified account access; never assume BRTI historical entitlement |
| Months 1–2 | Friction map, fixed target/loss/time replay, registered simple baselines; no false candle fills |
| Months 3–4 | Chronological target/loss/timeout models and coordinator; separate add/reentry/reduction experiments |
| Months 5–6 | Frozen forward shadow policy with full failure and skipped-action logs |
| Months 7–8 | Assess evidence and, only under a separately limited live-execution plan, compare actual fills; scaling requires demonstrated size-dependent economics |

Progress is evidence-driven rather than guaranteed by the calendar. A failed data, economics, uncertainty, or execution gate blocks the affected strategy. No model is promised to become profitable after eight months, and no autonomous real-money system is enabled by these documents.

## Primary grounding

- [Contract mechanics](https://help.kalshi.com/en/articles/13823838-crypto-markets)
- [BRTI stream and averaging boundaries](https://docs.kalshi.com/websockets/cfbenchmarks-value)
- [BRTI history and entitlement](https://docs.kalshi.com/cfbenchmarks/rest-passthrough)
- [Current book](https://docs.kalshi.com/api-reference/market/get-market-orderbook)
- [Book stream](https://docs.kalshi.com/websockets/orderbook-updates)
- [Historical tiers](https://docs.kalshi.com/getting_started/historical_data)
- [Selection bias and multiple testing](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)
