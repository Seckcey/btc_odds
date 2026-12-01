# Kalshi Bitcoin 15-minute contracts: fixed 3% net exit protocol

**Scope revised November 30, 2026 (America/Los_Angeles).** This document supersedes the active strategy recommendations in the earlier research design where they conflict. We now study only Kalshi's Bitcoin 15-minute markets, using their own books, trades, history, and the actual BRTI benchmark delivered through Kalshi as settlement context. Cross-exchange price discovery, other cryptocurrencies, and outside exchange feeds are excluded. Earlier cross-venue discussion remains historical research notes, not part of the active proposal.

**Status:** unvalidated research protocol. No profitable strategy, deployed model, or automatic trading is claimed. The user described a trading-book principle but did not identify the book; this document does not guess its identity or attribute a quotation to it.

## 1. The exact objective

Find an entry within a 15-minute market that has a sufficiently favorable chance of reaching an **executable 3% net return**, then sell when that target is available. The target does not rise because a much larger payoff later appears possible. If the position deteriorates or runs out of allowed time, reduce or exit according to a rule fixed before entry, including at a realized loss.

The working definition of 3% is **3% of the cash committed to that position, including its purchase fees**, after selling fees and actual fills. It is not a three-percentage-point move in the contract quote, 3% of the full account, or a guaranteed result on every trade. The definition must remain unchanged throughout an evaluation.

There is **no trade quota**. The system may examine a window many times and take zero positions. Specialization and model complexity describe the research effort, not evidence that an edge exists. Frequent trading is justified only by distinct executable opportunities and validated economics.

For fixed initial quantity `N`:

```text
C = total purchase cost + all purchase fees
net_sale_value = executable sale proceeds for N - all selling fees
net_return = (net_sale_value - C) / C

target reached when net_sale_value >= 1.03 * C
```

Compute sale proceeds from the bids that can absorb the intended quantity at the expected order-arrival time. A last trade, midpoint, best bid with insufficient size, or candle high is not proof the position could have been sold at the target. Kalshi's [order-book documentation](https://docs.kalshi.com/api-reference/market/get-market-orderbook) explains its complementary YES/NO bid representation; derive the correct buy ask and sell bid for the side actually owned.

If part of the position has already been sold, keep the original target accounting: required net proceeds from the remainder are `1.03*C - net proceeds already realized`. Do not restart the target on the remaining position. Tick sizes can make the first attainable return greater than 3%; sell at that first eligible executable level rather than holding out for a higher target.

## 2. A small target still has to pay the trading friction

Use the applicable market's fee schedule and actual per-fill rounding, not a guessed percentage of profits. For a round trip, include both buying and selling fees. Using the buy ask and sell bid already includes the spread; do not charge that spread twice. Additional slippage and partial fills still matter.

**Illustrative fee calculation, not a current-price quote:** suppose 100 contracts cost 50 cents each, the purchase fee is $1.75, and a possible sale at 55 cents has a $1.7325 selling fee. The position commits $51.75 and returns $53.2675 after selling fees. Profit is $1.5175, or about **2.93%**, so a 55-cent exit has not yet met the 3% net target. The exact next eligible price depends on the market's tick grid, fee calculation, and depth. These assumed fees illustrate the arithmetic; the replay must calculate its own verified fees.

### The stop-loss trap

Immediately after buying, mark the position to the amount it could actually realize by selling:

`entry_liquidation_drag = 1 - immediate_net_sale_value / C`.

A fresh position may already have a net liquidation loss larger than 3% because entry fees, spread, and exit fees are payable. A symmetric "+3% target / -3% stop" can therefore trigger a stop immediately without any adverse underlying move. Do not adopt that pair of numbers merely because it looks balanced.

Before admitting an entry, its preset loss budget must leave room beyond measured entry liquidation drag and execution uncertainty. If the budget is already exhausted, reject the entry. Do not widen the loss budget after entry to rescue a trade. This friction audit may show that a small net target is impractical at some prices or sizes; those states should be skipped.

## 3. Predict target-before-loss-or-time, not just the final winner

For a candidate entry at time `t`, define:

- `tau_target`: first future time the whole remaining position can be liquidated for the 3% net target under the fill model.
- `tau_loss`: first time the preset net loss boundary is breached, with the actual subsequent exit fill still simulated.
- `deadline`: earlier of entry time plus the maximum holding period and the market close minus a preset exit buffer.

The key forecast is the probability of reaching the target before the loss condition or deadline, accompanied by the distribution of realized losses and timeout returns. A sale at the target may still fail to fill after a quote changes; its modeled or observed outcome must reflect that.

The loss budget, maximum holding period, and close buffer are explicit protocol parameters. Choose a small, registered set after the initial friction/data audit and freeze each candidate before its forward test. No particular minute, holding period, or loss percentage is asserted to be optimal in advance. An entry is ineligible if too little time remains for its registered execution/exit process.

The first models should estimate calibrated target-hit probabilities and conditional loss/timeout outcomes from comparable historical states. A competing-outcomes model can distinguish target exits, loss exits, and time exits. Full settlement probability remains useful context for late-window risk, but it is not the primary objective of this strategy.

### A 60% hit rate may still lose money

If successful trades earn 3% net and unsuccessful trades lose an average `L` net, with no separate timeout category, break-even target-hit probability is:

`p_break_even = L / (0.03 + L)`.

| Average net loss on unsuccessful trades | Required target-hit rate to break even |
| --- | --- |
| 1% | 25.00% |
| 3% | 50.00% |
| 5% | 62.50% |
| 10% | 76.92% |

At a 60% hit rate, 3% winners and 5% average losers produce `0.60*3% - 0.40*5% = -0.20%` per equal cash commitment. These are arithmetic examples, not forecasts of achievable loss sizes. The friction audit can rule out some small-loss examples. In actual evaluation, retain timeouts as their own return distribution rather than forcing them all into one assumed loss.

Use realized loss averages **and tail losses**. A stop is a decision rule, not a guaranteed fill price. A sudden move, inadequate depth, delayed response, or close before execution can create a substantially larger loss.

## 4. Learn this market's paths

### Allowed information

Use only:

1. Kalshi Bitcoin 15-minute market metadata, official strike/rules, trade prints, order-book snapshots/deltas, and outcomes.
2. The BRTI values and relevant averaging fields delivered through Kalshi, as the contract's settlement reference.
3. Our own recorded decision, order/fill, fee, and position history when authorized and configured.

Public market activity is not a named trader's complete betting history. Do not infer identities or private positions from anonymous trade prints. Any own-account history has a different authenticated access boundary from public market data.

The [official crypto explanation](https://help.kalshi.com/en/articles/13823838-crypto-markets) describes opening/closing reference averages. Preserve each market's actual comparator, rounding, and official strike. The [BRTI stream documentation](https://docs.kalshi.com/websockets/cfbenchmarks-value) defines different boundaries for trailing and quarter-hour averaging fields; validate them rather than treating every displayed average as identical. BRTI here is settlement context received through Kalshi, not an outside venue-arbitrage signal.

### Comparable states at comparable times

For each potential decision, retain the path prefix available then: seconds remaining, selected side's ask/bid/depth, spreads, recent quote/trade changes, order-flow imbalance, time spent at price levels, current benchmark relative to strike, recent benchmark volatility, and the observed part of the closing average. Normalize relevant changes with past information and compare states at matched time remaining.

The question is: **when this market previously looked like this at this point in its window, how often could a position of this size actually earn 3% net before its registered loss/time exit, and what did the unsuccessful trades cost?**

Do not match using a window's eventual high, low, volatility, or final outcome. Those are future information. A final YES winner can contain an unsuccessful early YES round trip, and a final NO winner can contain a profitable earlier YES trade. Settlement outcome alone cannot label all entry/exit opportunities.

## 5. Several models, one narrow decision

Use a small ensemble specialized in this one market:

| Module | Output |
| --- | --- |
| Historical path model | Target/loss/timeout frequencies and return distributions from earlier comparable prefixes. |
| Kalshi book/flow model | Calibrated short-horizon changes in this contract's executable prices and liquidity. |
| BRTI/volatility context model | Reference uncertainty, jump/regime flags, and closing-average context. |
| Execution model | Delay-adjusted entry/exit price, available size, partial fills, and complete fees. |
| Independent risk/data-health checks | Validity, maximum position loss, available cash, pending commitments, and reasons to skip or exit. |

The coordinator is deterministic and versioned. Its output is an eligible entry or wait decision, followed by hold/reduce/exit decisions for a fixed position. Fit combination weights only on earlier out-of-sample model predictions. Correlated models are not independent votes. Add a model only if a same-panel ablation demonstrates useful forward value after its latency and failure modes are included. An LLM may assist offline research and explanations; it does not improvise target changes per tick.

The 3% target is a mechanical exit instruction once available under the protocol. Do not override it because a model now predicts a much larger upside. Before entry, a positive projected return can still be insufficient if waiting has greater expected value, uncertainty is large, or the available size is too small.

## 6. Keep the first position fixed

The first test uses one fixed entry position per market, with any partial entry handled under a preset acceptance/cancellation rule. No automatic additions, averaging down, switching sides, or repeated reentry after a completed trade. That makes it possible to identify whether the requested small-profit exit discipline works.

This is an initial experimental control, not a permanent claim that only one trade per market could work. A separate later policy may permit repeated round trips, but reentry requires a fresh qualifying setup, a flat/reconciled prior position, enough time remaining, and the same fee/risk/turnover checks. Closing at +3% and immediately buying back on the unchanged signal is not automatically another opportunity.

Adding money can change both the position cost and the required proceeds, moving the finish line and masking a failed original decision. A later, separately registered adding arm may specify exact permitted circumstances, maximum total loss, and target accounting before entry. It must be evaluated independently against the fixed-position baseline. It cannot ratchet the target upward to pursue a larger win or reset the loss budget to avoid recording a loser.

Reduction and loss exits remain allowed in the first test. After a reduction, track original committed cash, realized proceeds, remaining exposure, and the original target consistently. Do not report a profitable partial sale as a winning completed trade while hiding an unsold losing remainder.

### Frequency and order discipline

Keep these counters separate: **model evaluations, order submissions, fills, contracts, and completed round-trip positions**. Buying 1,000 contracts in one order is one position; receiving 20 partial fills does not create 20 independent wins. Many positions within the same 15-minute market remain exposed to shared paths and liquidity, so uncertainty estimates must preserve that dependence.

A higher-frequency policy needs a predeclared minimum net edge, a cooldown/fresh-signal rule, an order/turnover budget, and limits on aggregate inventory and pending commitments. Repeated fees, queue changes, adverse selection, and order-cancel latency can overwhelm a small target. Those controls should be tested as part of the policy rather than bypassed to achieve a desired trade count.

Serialize or otherwise reconcile pending order intents before acting again on the same signal. Give each intent an idempotent identifier and record the decision-state version, submitted quantity, acknowledgments, partial fills, cancels, and remaining commitment. An unacknowledged order is not safely assumed absent. A changed quote should cause a new decision only under the documented state/update rules, not duplicate the original bet every time the feed refreshes.

The completed-position target remains fixed at 3% net under the accounting above. More activity cannot silently increase the target, hide an unclosed remainder, or move the loss limit. A valid outcome for any window, day, or observed market state is no trade.

## 7. Replay and forward-test requirements

- **Capture whole windows.** Keep winners, losers, skipped markets, unfilled entries, partial exits, outages, and missing-data intervals. Retain every attempted model/parameter variant.
- **Replay only received information.** Store source and local receipt timestamps. An event cannot influence an earlier decision because it is backfilled later.
- **Use depth at order arrival.** Snapshot observations need latency assumptions; historical candles cannot prove fillability. A target touch without enough executable quantity is not a hit. [Kalshi's current order book](https://docs.kalshi.com/api-reference/market/get-market-orderbook) and [snapshot/delta stream](https://docs.kalshi.com/websockets/orderbook-updates) have different roles from [historical trades/candles](https://docs.kalshi.com/getting_started/historical_data).
- **Keep original costs.** Reconcile actual buys, all fees, sales, remaining quantity, and any eventual settlement. Report complete position P&L.
- **Split by complete markets and time.** Rows from one window stay together; use chronological train/calibration/test blocks, then a frozen forward shadow period. Account for day-level dependence when measuring uncertainty.
- **Compare genuine policies.** Alternative entry/exit rules may be replayed on future paths as outcomes, but the model must not see those paths at decision time. The hindsight-best exit is an oracle benchmark, not a strategy result.
- **Stress the claim.** Recalculate with worse delay, fewer fills, deeper execution, gaps, and tail moves. Report unique markets, committed cash, target-hit probability, average/tail losses, timeouts, fee burden, drawdown, and coverage.

## 8. Concrete progression and decision gates

1. **Friction audit:** map required 3%-net sale prices and immediate liquidation drag across observed entry prices, spreads, sizes, and time remaining. Identify whether eligible opportunities exist at all.
2. **First-passage dataset:** replay fixed-size candidate entries with frozen target/loss/time rules. Store every resulting exit path, including failures and unresolved fills.
3. **Simple models:** fit conditional outcome tables and calibrated logistic/competing-outcome models before increasing complexity. Test a small registered set of rules.
4. **Chronological evaluation:** compare complete policy P&L with uncertainty, execution stress, and parameter sensitivity; inspect what drives losses as carefully as target hits.
5. **Frozen shadow period:** log live decisions with the same rules. No target ratcheting or tuning on the holdout.
6. **Execution evidence:** only a separately limited later experiment can establish how actual fills differ from simulation. A model's successful paper target hits do not establish that live execution will match.

Pass only if the **whole policy** has favorable net results and tolerable tail loss across multiple forward periods, survives reasonable execution stress, and is not driven by a few lucky paths or selective exclusions. A high target-hit rate by itself does not pass. If fees and average losses overwhelm the fixed small gain, reject the approach or revise it on development data and collect fresh evidence; do not quietly replace the 3% objective with hoping for the $1 settlement.

The intended specialization is clear: become good at recognizing and executing one repeatable, small-profit opportunity in Kalshi's Bitcoin 15-minute market, then close the trade when the predefined net objective is available. Whether that opportunity exists remains a measurable research question.
