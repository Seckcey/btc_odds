# Bitcoin 15-minute contract research design

**Research date: November 30, 2026 (America/Los_Angeles).** This is a private experiment for a small, separately limited bankroll. The objective is to discover whether any reproducible, executable advantage exists. This document does not establish an advantage, deploy a persistent collector, or authorize/place an order.

**Scope: Bitcoin only.** This choice keeps the benchmark, data pipeline, and experiments focused; it does not assume Bitcoin is the most volatile cryptocurrency. The proposed adaptation is to market conditions and demonstrated opportunity, not a rule that automatically wagers more when BTC becomes more volatile.

## 1. What we are trying to predict

Continuously monitor the current 15-minute contract and the underlying Bitcoin benchmark, then decide **wait, enter, add, hold, reduce, or exit** from the information available at that moment. Exiting at a realized loss is an available action. Historical paths should tell us how comparable situations evolved at the same time remaining. No fixed entry minute or mandatory hold-to-expiry rule is assumed to be best in advance.

Predict the actual settlement condition of each Kalshi contract, then compare that probability with a price available for the intended quantity. A directional accuracy target such as 60% is insufficient: profitability depends on entry prices, fees, fills, and losses as well as wins.

For a buy held to settlement, estimated profit per contract is approximately `probability_of_winning - entry_price - entry_fee_per_contract - execution_cost_allowance`. If the executable ask is already used, do not add the bid/ask spread a second time. An early exit must use its available bid depth and selling fee as well as the original buying fee in realized P&L.

Kalshi's [official crypto explanation](https://help.kalshi.com/en/articles/13823838-crypto-markets) describes 15-minute contracts as comparing the reference-index average in the minute before closing with that in the minute before opening. The actual ticker's rules and published strike control. Preserve the comparison operator, decimal rounding, final result, and rules version. Do not use an unrelated exchange's candle open/close as the settlement label. Later-retrieved benchmark values may include revisions, so retain contemporaneous data and actual settlement results.

## 2. Test these hypotheses in order

| Priority | Falsifiable hypothesis | Initial model | Main disproof to seek |
| --- | --- | --- | --- |
| 1 | Some quotes misstate the probability implied by distance to strike, remaining time, and current volatility. | Benchmark-aware Gaussian diagnostic, then an empirical residual distribution. | A market-price baseline is equally calibrated and our apparent advantage disappears after executable prices and fees. |
| 2 | Some final-minute quotes underweight the already observed portion of the settlement average. | Conditional distribution of the remaining samples. | Favorable quotes vanish before arrival, or the market already accounts for averaging. |
| 3 | Underlying-price or order-flow information sometimes reaches Kalshi prices with usable delay. | Regularized logistic model with cross-venue prices and order-flow features. | The apparent delay arises from timestamps, feed latency, or fills occurring only when our forecast becomes stale. |
| 4 | A small number of volatility/liquidity states create repeatable overreaction or underreaction. | Shallow boosted trees compared with the same simpler baselines. | The result depends on a narrow historical period, many tuned filters, or unrealistic fills. |

Passive market making and multi-contract relative value are later experiments. A quote touching a price is not proof of a passive fill. Contracts with different benchmarks, times, or comparators are not interchangeable hedges.

### Volatility-adaptive selection and additional entries

Record a short-window and a longer-window realized-volatility estimate, their ratio, jump flags, liquidity, spread, and elapsed/remaining time. Fit or validate regime boundaries only on training data. A sudden increase in short-window volatility can mean a probability change, a worse model fit, or less executable liquidity; it is not automatically an entry signal.

At a fixed positive distance above the strike, increasing uncertainty generally moves a symmetric model's YES probability toward 50%. At a fixed negative distance it generally moves it upward toward 50%. A volatility change can therefore create value on one side, remove it on the other, or leave both sides unattractive after cost. Measure the probability change and compare it with the new executable price.

A simple evaluation first uses one entry per market to isolate the signal. The requested full policy also permits additional entries, partial reductions, and exits; each additional fill must pass a fresh incremental-value calculation using current information, depth, fees, and conservative uncertainty. Maintain one aggregate inventory and maximum possible loss for the entire market. Ten fills in one quarter-hour contract are ten entries into one settlement outcome, not ten independent bets. Cross-window and same-day dependence also remain relevant.

Sizing should depend on cumulative contract exposure and conservative estimated outcome probability, with explicit caps on loss and open positions. Do not blindly divide stake by spot volatility or increase stake in proportion to volatility: a binary payoff's risk depends on probability, entry price, remaining averaging samples, and existing inventory. Stale data, jumps outside the trained regime, or excessive forecast uncertainty should reduce participation or suspend entries even when apparent price differences become larger.

[Albers et al.](https://arxiv.org/abs/2108.09750) found useful BTC microstructure and cross-venue information at very short horizons, including 500 milliseconds, and emphasized transaction costs and maker-backtest difficulty. This motivates hypothesis 3; it does not demonstrate a profitable 15-minute Kalshi strategy. [Gould and Bonart](https://arxiv.org/abs/1512.03492) support queue imbalance as a simple predictive baseline in equities, with the same limitation on transferring results to another venue and instrument.

## 3. Conditional-average baseline: discrete derivation

This is a transparent diagnostic, not a calibrated trading model. Assume the validated settlement sampler uses `N = 60` equally weighted observations. If its actual behavior differs, replace this sampler before interpreting probabilities.

Let `k` samples be observed, `m = N - k` samples remain, and `C` be the sum of observed samples. At the decision time the latest benchmark is `x`. The remaining sample times, relative to that decision, are `0 < t_1 < ... < t_m`. Use the model

`X(t_j) = x + drift * t_j + sigma * W(t_j)`,

where `W` is standard Brownian motion and `sigma` is dollars per square-root second. Independent increments over `delta_j = t_j - t_(j-1)`, with `t_0 = 0`, contribute to the future sum with weights `m, m-1, ..., 1`.

For final average `A = (C + sum(X(t_j))) / N`:

```text
mean(A | observed information)
    = (C + m*x + drift*sum(t_j)) / N

variance(A | observed information)
    = sigma^2 / N^2 * sum((m-j+1)^2 * delta_j, j=1..m)
```

For evenly spaced future samples separated by `delta` seconds:

```text
variance(A | observed information)
    = sigma^2 * delta * m*(m+1)*(2*m+1) / (6*N^2)
```

This discrete variance includes uncertainty shared by future samples. Treating them as independent prices substantially understates uncertainty. Treating the payoff as a terminal tick models a different event.

For an effective threshold `K_eff` and positive standard deviation:

`P(A >= K_eff) = Phi((mean(A) - K_eff) / sd(A))`.

`K_eff` must reflect the verified comparator and rounding convention if those matter. The companion diagnostic deliberately does not invent that convention. If variance is zero, equality must be evaluated explicitly; a continuous distribution's zero tie probability is no longer applicable.

The average needed from the remaining samples is `(N*K_eff - C) / m`. For example, if 40 observed samples average $100 above a $100,000 threshold, the remaining 20 must average $99,800 to make the full average exactly $100,000. A current tick just below $100,000 does not by itself make a NO settlement likely.

Use zero drift as the first benchmark. Then test an empirical, jump-aware distribution and conservative uncertainty adjustments. Volatility and any drift estimates must use only data available before the decision. Neither Brownian assumptions nor a Gaussian tail should be trusted merely because the code is correct.

### Benchmark boundary warning

The official [CF Benchmarks WebSocket documentation](https://docs.kalshi.com/websockets/cfbenchmarks-value) exposes both a trailing average that excludes the current tick and a quarter-hour final-minute average that includes the closing tick and excludes the start boundary. They are different fields with different windows. Validate their relationship to the contract's opening reference and settlement before labeling history. Record source times and sample counts, not only displayed averages.

The [5Hz feed](https://docs.kalshi.com/websockets/cfbenchmarks-value-5hz) supplies raw ticks without these averages. Do not silently turn a 60-sample model into a 300-sample model. [Historical reference data](https://docs.kalshi.com/cfbenchmarks/rest-passthrough) requires authenticated access and an appropriate account entitlement; access has not been assumed or granted by this document.

## 4. Within-window state and action policy

The unit of research is a complete 15-minute market trajectory. The policy is evaluated repeatedly inside that trajectory, with actual elapsed and remaining time as inputs. A stream update may trigger reevaluation; inference can also be rate-limited to a measured cadence. A new tick does not require a new order.

### State at a decision

Include the official opening reference; seconds remaining; current benchmark and its freshness; the observed portion of the settlement average; trailing returns and their shape; fast and slow volatility; jump/liquidity state; current YES/NO prices and depth; and our filled plus pending inventory. Include available cash, maximum loss already committed, and time spent waiting. Keep benchmark-dollar movement separate from changes in a contract's probability price.

The trajectory representation may include returns over the previous 5, 15, and 60 seconds; running highs/lows and drawdowns **observed so far**; movement relative to the opening reference; the fraction of the final averaging window already known; order-flow changes; and Kalshi's response to benchmark movement. Those lookback lengths are initial candidates, not discovered optimum settings.

### Comparable historical paths

Align histories by seconds remaining or elapsed, using predeclared time buckets plus the exact remaining time. Compare a current state with paths that were in a similar observable state at that point, rather than with windows that happened to finish similarly. Useful normalization includes distance to strike divided by estimated remaining benchmark uncertainty, trailing moves divided by past volatility, relative spread/depth, and contract-price changes. Use a floor for near-zero volatility and retain raw values so normalization cannot hide jumps.

Calculate every normalization and path feature from the available prefix only. The final high, final low, final volatility, final average, and future best entry price cannot enter the current feature vector. Labels may use subsequent outcomes, but all rows from one contract must remain in the same validation group. Comparisons should be chronological: neighbors, scaler parameters, regressions, and calibration must be fitted only using earlier data. Recent and older comparable paths can be evaluated separately to identify regime changes.

An interpretable conditional-probability model with calibrated logistic regression is the first implementation; empirical matched-state outcome tables are a useful cross-check. Add shallow nonlinear models only if they improve forward calibration and executable policy P&L. Do not begin with reinforcement learning: it would add policy flexibility before the probability model and simulator are trustworthy.

### Multiple models with one accountable coordinator

Use several complementary quantitative models, each with a documented output, rather than asking several language models to vote on a bet. Begin with the simple baseline, then add components only when they demonstrate incremental forward value.

| Component | Output | Role in the decision |
| --- | --- | --- |
| Settlement-average model | Distribution of the remaining reference samples and final payout probability. | Encodes the actual contract and partially known closing average. |
| Volatility/regime model | Fast/slow volatility, jump probability, regime uncertainty. | Supplies conditional uncertainty and identifies situations outside the trained domain. |
| BTC/Kalshi microstructure model | Calibrated settlement-probability correction or a clearly specified short-horizon price forecast. | Tests order flow, cross-venue information, quote response, and depth. |
| Historical matched-path model | Outcomes and future opportunity distributions for comparable prior prefixes. | Provides an interpretable empirical check, with neighbor count and recency. |
| Execution/fill model | Arrival-time price/depth, fill probability, partial fills, selling cost, and delay uncertainty. | Converts a proposed action into a distribution of executable results. |
| Independent risk/data-health module | Hard eligibility and exposure checks; explicit veto reasons. | Blocks decisions on invalid data or beyond configured inventory/cash/loss limits. |

These outputs are not interchangeable votes. A volatility forecast, a 5-second price forecast, and a settlement probability answer different questions. Transform and calibrate them for a documented role before combination. Fit any probability-combination weights or stacking model using rolling out-of-sample predictions from earlier folds. Models trained on overlapping data have correlated errors; three agreeing forecasts are not three independent pieces of evidence.

The coordinator is deterministic, versioned code. It receives synchronized model outputs with their input cutoffs, evaluates the same WAIT/ENTER/ADD/HOLD/REDUCE/EXIT action set, incorporates execution costs and current inventory, applies independent vetoes, and records its decision and reasons. Any risk-sensitive objective, ensemble weight, update schedule, or fallback must be fixed for each forward test. Agreement cannot override a veto. A stale component may trigger a previously validated reduced model or a pause, never an improvised replacement.

An LLM can help offline with research, incident review, feature proposals, and readable explanations of the logged decision. It should not be a per-tick latency bottleneck or an unversioned authority that changes weights, limits, or trades on the fly.

### Entering, adding, reducing, and exiting

An entry occurs only if its price, quantity, and delay-adjusted opportunity justify it. For an additional YES contract held to settlement, its simple expected incremental profit is `p_now - new_execution_price - incremental_fee - extra_execution_cost`; for NO, replace `p_now` with `1 - p_now`. Use the marginal depth consumed by the new quantity, not the first quote or an earlier entry price.

An add must be justified by its own expected value. Lowering the average cost of an existing position is not evidence of an edge. Existing acquisition costs are sunk for this incremental comparison, but inventory, remaining bankroll, pending orders, and aggregate loss limits are still binding. Positive expected value alone does not require an add: the additional concentration or the opportunity to wait for a better risk-adjusted decision may make holding preferable.

For one owned contract with current settlement-win probability `p`, the simple expected advantage of selling now over holding that contract to settlement is `executable_bid - selling_fee_per_contract - p`, before additional execution allowances. Use the probability for the side actually owned. A positive value favors selling on this narrow expected-dollar comparison. An exposure limit or risk-sensitive objective can also favor reducing even when the hold-to-settlement expected value is slightly higher.

The original entry price does not appear in that sell-versus-hold comparison because its cost has already been incurred. It remains necessary for realized P&L, cash, exposure, and tax accounting. For example, a contract bought at 60 cents can reasonably be sold at 43 cents if its current probability of paying $1 has fallen sufficiently below the net sale proceeds. Conversely, being down on an entry is not itself evidence that selling is optimal. Avoid breakeven anchoring, mandatory averaging down, and stop levels chosen after seeing which historical trades recovered.

For a completed round trip, realized P&L is `sale_proceeds - purchase_cost - purchase_fees - sale_fees`, with actual quantities and partial fills reconciled. Rapid entry/exit reversals must pay both legs; a simulated policy must not receive midpoint exits or free liquidity. REDUCE sells only part of the inventory; EXIT liquidates the eligible remaining inventory to the extent actual depth permits. A requested exit is not assumed filled until its modeled or real execution is recorded.

For an empty inventory, no action is **wait**; with an existing inventory, no new action is **hold**. Both preserve the possibility of acting later, subject to time running out. The initial policy can use conservative thresholds and explicit exposure limits. To claim optimal entry, addition, or exit timing, we would additionally need a validated model of how future benchmark states, executable quotes, and opportunities evolve.

### Comparing action values honestly

Separate two forecasts: (1) calibrated probability of final settlement, and (2) the distribution of future feasible execution opportunities. The first is enough to screen an immediate hold-to-settlement entry. It does not by itself tell us the value of waiting.

Compare candidate action values on the same basis, such as expected terminal bankroll or a predeclared risk-sensitive utility, using current inventory and a fixed future policy. Estimate `Q(state, wait/hold)` by replaying or simulating subsequent observable states and letting that frozen policy act. Estimate `Q(state, enter/add/reduce/exit quantity)` with the resulting inventory, arrival-time execution, costs, and the same continuation policy. Choosing the best realized future quote after looking at history is an oracle benchmark, not an executable waiting or exit strategy.

The opportunity to wait and model uncertainty can justify a material entry buffer. Learn or set that buffer using development folds and freeze it for forward evaluation. For repeated entries, also track maximum cumulative exposure, correlated loss, remaining cash, and pending orders so the system cannot repeatedly commit the same budget.

### Research pseudocode — no execution implementation

```text
on benchmark/book update:
    reconcile filled inventory and pending commitments
    assemble current state using only messages already received
    if feeds are stale, sequence gaps unresolved, or regime unsupported:
        record WAIT or HOLD with the reason
        return

    estimate calibrated settlement probability and uncertainty
    consider WAIT/HOLD and permitted ENTER/ADD/REDUCE/EXIT quantities
    reject quantities violating market, session, cash, or pending-order limits
    price buys at asks and sells at bids at measured order-arrival delay
    compute incremental costs and conservative action-value estimates
    retain the frozen continuation policy when estimating waiting value

    if no action exceeds WAIT/HOLD by the predeclared uncertainty margin:
        record WAIT or HOLD
    else:
        record the best eligible action as a shadow decision
    update shadow inventory only under the documented fill simulation
```

Report the whole policy's net performance and drawdown, plus results by entry/exit time, path state, add number, partial reductions, and realized loss exits. Multiple actions in one contract share its final outcome; count unique markets and day blocks alongside the number of fills. A profitable first-entry policy is not evidence that its add or exit policy also works.

### Learn from all winners and losers

Retain every observed window, including winners, losers, skipped markets, canceled/unfilled decisions, missing-data intervals, and both successful and unsuccessful exits. Distinguish the final contract outcome from the result of a particular trading policy: a YES-settled window can still lose money after an expensive entry and premature exit, while a NO-settled window can include a profitable earlier YES round trip. The final outcome is a valid label for settlement probability, but not a sufficient label for every possible entry, add, or exit.

Keep complete subsequent price and executable-quote paths for offline outcome analysis and counterfactual policy replay, while keeping that future information out of the features available at the earlier decision. Use the same forward folds to compare a policy that held, reduced, or exited; never teach the model the hindsight-best action as if that action were known in real time. Counterfactual results are conditional on the fill simulator and become less credible when our proposed size would change the book. Do not discard missing or inconvenient records to improve the curve: flag them and report coverage, exclusions, and conservative sensitivity results.

## 5. Data to retain

Store immutable raw messages plus reproducible normalized tables. Preserve Decimal strings for money. Every feature table needs an explicit `available_at` timestamp.

Collect broadly enough to test useful information, while admitting streams into the live policy only after validation. Prioritize Kalshi market definitions/books/trades/results; the actual BRTI reference; a few liquid BTC spot/derivative venues' prices, trades, and depth; and our own decision/fill history. Additional documented BTC context such as funding, open interest, liquidations, or scheduled macro-event flags can be research candidates when accessible, with their release time, revision policy, and coverage recorded. More streams are not automatically more independent information or more profit.

**Trading-history scope:** public trade prints and order-book activity are aggregate market observations. Do not assume that they reveal a named participant's full betting history or position. The user's own account history requires the corresponding authenticated access, if separately configured. Other users' private trades or accounts are not available simply because their market transactions contributed to the public tape. Explicitly shared or documented public participant data must retain its actual coverage and provenance; do not manufacture identities or complete histories from incomplete prints.

Kalshi Social does support voluntarily public positions, statistics, recent-trade attribution and follower alerts. These are distinct from the anonymous API tape. The official help page says stats can lag and include unrealized positions; no supported bulk social-history API was established in this research. Treat any authorized public social signal as an optional input, evaluate it only after its actual receipt time, and select accounts using performance that was already known then. Prefer persistent BTC-specific performance with uncertainty estimates over today's global profit leaderboard. See [Kalshi Social visibility](https://help.kalshi.com/en/articles/13823809-how-does-the-kalshi-social-leaderboard-work) and `DATA_SOURCES.md`.

| Dataset | Essential fields |
| --- | --- |
| Market definitions | ticker, event/series, creation/open/close time, official strike, comparator, rounding, benchmark, rules text/hash, fee schedule/version, settlement result/value |
| Order book | session ID, snapshot/delta, subscription and sequence, side, price, quantity, exchange timestamp, local receive UTC and monotonic time, depth, gap flags |
| Trades | trade ID, market, price, quantity, taker side when available, source and receive times |
| Benchmark | index, raw value, raw upstream message, source/receive times, published average fields, sample counts, window boundaries, revision/quality flags |
| External BTC data | venue/instrument, trades, bid/ask/depth, source/receive times, sequence, connection state |
| Decisions | decision ID, market, model/feature version, training cutoff, input availability, forecast/uncertainty, proposed side/size/limit, skip reason |
| Execution/settlement | send/ack/fill/cancel times, partial quantity, queue assumptions, fees, cost, settlement, net P&L, data-quality exclusions |
| Source/model registry | provider, endpoint/channel, instrument, schema/version, license/access basis, clock semantics, revision policy, coverage, ingest session, feature and model dependencies |

Keep source time, exchange forwarding time, and our receipt time separate. A model cannot use a message before receipt just because its upstream timestamp is earlier. Monotonic clocks require a session identifier because their origin changes after restart.

Join streams as of information actually received at the decision, with freshness bounds and explicit missingness. Do not backfill a late message into an earlier live state. Preserve raw data so clock corrections and feature changes can be reproduced without rewriting history. A stream with unavailable or ambiguous timestamps cannot substantiate a subsecond lead/lag claim.

Kalshi's [historical API](https://docs.kalshi.com/getting_started/historical_data) separates recent and archived records using published cutoffs. Read both tiers and deduplicate IDs. Its [order-book endpoint](https://docs.kalshi.com/api-reference/market/get-market-orderbook) is a current book, not a historical archive; the [WebSocket channel](https://docs.kalshi.com/websockets/orderbook-updates) provides snapshots and deltas to record going forward. YES asks derive from complementary NO bids and vice versa. Candles alone cannot establish historical fillability.

## 6. Validation protocol

1. **Register experiments.** Start with the four hypotheses above and a small parameter budget. Log every attempted variant and rejection. [Bailey and Lopez de Prado](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf) explain why searching many strategies inflates the apparent performance of the eventual winner.
2. **Use chronological folds.** Train on the past, calibrate on a later block, then evaluate on a subsequent untouched block. Keep all observations from one contract together. Purge overlapping labels/lookback contamination around boundaries; never random-split quote rows.
3. **Separate prediction and execution.** Evaluate probability calibration/Brier score against a market-price baseline, and separately evaluate economic P&L. Freeze entry rules before replay. First establish a continuously evaluated entry/wait baseline with at most one entry per market, held to settlement; entry time is chosen from current state rather than fixed in advance. Then evaluate the requested enter/add/hold/reduce/exit policy with aggregate inventory and a consistent continuation policy, not as independent wagers. Use both buying and selling costs for early exits and retain loss exits in the record.
4. **Replay arrival, not observation.** A taker can fill only at available depth when the simulated order arrives. Stress measured delay, missing data, partial fills, and price movement. Use actual dated fees. Report fill uncertainty explicitly.
5. **Treat passive fills separately.** Price-time priority and queue position matter; Kalshi documents [queue positions](https://docs.kalshi.com/api-reference/orders/get-queue-positions-for-orders). A paper order is not known to have filled merely because a trade printed at its price. Do not credit unvalidated maker rebates or optimistic fills.
6. **Assess dependence.** Bootstrap net P&L by day or appropriate event blocks, not individual quote updates. Report calibration by price/time/volatility bucket, worst drawdown, consecutive losses, concentration, fill rate, and sensitivity to assumptions.
7. **Keep the final holdout closed.** Once a holdout result influences an edit, it becomes development data. New rules require new forward evidence.
8. **Demand incremental value from each stream and model.** Compare the ensemble with and without a component on the same chronological evaluation panel, execution assumptions, and action budget. Measure calibration and net policy P&L, plus latency, coverage, and failure behavior. If dropping a stream does not worsen forward results, its complexity has not earned a production role. Record all attempted additions, including failures; test component outages and fallback behavior. Do not attribute an improvement to a new model when it came from evaluating an easier subset of markets.

## 7. Six-to-eight-month sequence

| Stage | Work | Required evidence |
| --- | --- | --- |
| Weeks 1-2 | Deploy and audit recorder; resolve API access; verify benchmark and fee behavior. | Reproducible samples/results, known gaps, and measured latency. |
| Months 1-2 | Backfill accessible records; implement path features, calibrated probabilities, continuous entry/wait baselines, and conservative replay. | No look-ahead; usable execution data; documented hypothesis register. |
| Months 3-4 | Walk-forward evaluation across market conditions; compare wait/enter/add/hold/reduce/exit policies and freeze each fold's rules. | Calibration and whole-policy net performance survive additional periods and worse execution assumptions. |
| Months 5-6 | Run frozen live shadow decisions with continuous recording. | Forward performance agrees reasonably with replay; all failures and skipped trades remain logged. |
| Months 7-8 | If gates pass, propose a separately limited execution experiment; otherwise extend observation or stop. | Actual fill/cost evidence before any scaling decision. |

There are roughly 17,000 quarter-hour windows in six months and 23,000 in eight, before outages or missing listings. A strategy selecting 5% gets roughly 850-1,150 selected markets, not millions of independent trials. Correlation reduces effective evidence further.

## 8. Proposed pass/fail gates

These are research decisions, not established guarantees. Agree them before viewing the final holdout:

- **Data gate:** reproducible opening reference and settlement labels; no unknown sequence gaps at entry; no unavailable inputs in features. Any unresolved failure blocks that decision.
- **Prediction gate:** useful out-of-sample calibration in the actual trading region, with uncertainty quantified. A high overall win rate alone does not pass.
- **Economic gate:** positive net P&L under conservative executable prices and the correct fees, with a day-block confidence analysis and a meaningful margin against execution uncertainty.
- **Robustness gate:** performance survives additional forward periods and reasonable delay/cost stress, and is not explained by a few extraordinary trades or one regime. Report all tried variants.
- **Operational gate:** restart reconciliation, stale-feed detection, bounded exposure, duplicate-order prevention, logging, and a hard stop are tested before a live proposal.
- **Scale gate:** actual fills support the claimed edge at the proposed quantity. More size must not be assumed to preserve price or opportunity frequency.

Failure means revise the hypothesis on development data, collect fresh evidence, or stop. Never increase bet size to recover a loss, and never change thresholds simply to force more trading. The default decision is no trade when the model, data, price, or uncertainty does not justify an entry.

## 9. What this package does not establish

Historical direction statistics and the companion probability diagnostic are not a validated trading edge. The code does not connect to a trading account or place bets. Persistent collection and authenticated benchmark access require a separately configured runtime. No collector or live bot is claimed to be running merely because this document and code exist.
