# The 37 accounts and what changes in each test

[Handbook](README.md) · [Every page](dashboard.md) · [Recipe details](recipe-details.md) · [Run a comparison](research.md)

The IDs below are the stable recipe **keys**, useful in Fair test plans and saved reports. The ledger also records a versioned experiment identifier. Preserve the key, version, cohort and observation window when comparing results. All balances and fills here are simulated.

## The common Quiet market signal

See [the policy and entry checks](../../src/kalshi_btc_lab/walk_forward.py), [book features](../../src/kalshi_btc_lab/features.py) and [the five initial recipes](../../src/kalshi_btc_lab/quiet.py). A 15-minute round has 900 seconds. The standard entry window begins 180 seconds after the open and requires at least 60 seconds remaining. The late variant begins at 480 seconds. Each side is evaluated against a usable book.

| Check | Standard setting |
|---|---|
| Best ask on the chosen side | 90.5–95.8 cents. The lower band instead uses 85–89 cents. |
| Spread | At most 0.8 cent, or 1 cent in the lower band |
| Available depth | At least 250 contracts across the top three bid levels. A full-size entry and liquidation audit prices 100 contracts. |
| Recent observations | At least 12 usable books in 60 seconds. Volatility at most 0.012, dip at most 0.010 and signed 30-second change at least zero, in price units. |
| Earlier high and entry friction | Earlier side bid strictly below 0.960 and estimated drag at most 0.045 |
| Target feasibility | A specified goal must have room after fees. The original 3% family has an additional reachability check. A smaller order does not bypass the common full-size screen. |

Unless overridden below, these accounts start at $2,000 and try to buy 100 contracts. Early exits aim for 3% **net**, stop at a modeled 20% loss, or try to sell after five minutes or with 15 seconds left. These are sale triggers. They cannot guarantee the target price. A missed entry can leave the account unchanged. A partial exit can leave exposure through settlement. Each account has its own cash, reserves, broker and history. No automatic refill or borrowing occurs.

### Why a loss can cost many wins

Imagine a 95¢ ticket on one outcome. A correct ticket held to settlement pays $1. The first 95¢ returns what you spent. Only 5¢ is profit. If the prediction is wrong, the ticket pays $0 and the full 95¢ is gone. [Kalshi explains the distinction between payout and profit](https://help.kalshi.com/en/articles/13823844-portfolio-balances-and-positions).

| Identical contracts on one outcome | Money spent | Profit if right | Loss if wrong |
|---:|---:|---:|---:|
| 1 | $0.95 | $0.05 | $0.95 |
| 5 | $4.75 | $0.25 | $4.75 |
| 52 | $49.40 | $2.60 | $49.40 |
| 100 | $95.00 | $5.00 | $95.00 |

This example assumes all contracts fill at 95¢ and ignores fees. They all settle on the same result. One loss offsets 19 wins at any of these sizes. Fees increase the number of wins required. A larger order can also get a worse average fill when the best price has limited quantity.

A **$50 position** describes the total purchase across all tickets. Each winning ticket in these games pays $1. At a price of 50¢, 100 tickets cost $50 and return $100 if they win, a $50 gain before fees. At 95¢, 52 whole tickets cost $49.40 and return $52 if they win, a $2.60 gain before fees. Paying a full $1 per ticket would leave no potential gain at settlement. A spending limit must also leave room for fees. The number of contracts is a different setting from the dollars available in the account.

The Original paper test specifies 100 contracts so you can compare repeated attempts at the same size. This is a choice in the experiment. The size comparisons below vary that choice. Early sales have a different payoff. The Original recipe seeks about $3 in profit per $100 committed and attempts a sale at about $20 in losses per $100 committed. At exactly those two outcomes, seven wins cover one loss. Actual fills, timed exits, fees and settlement matter. Compare **average net win**, **average net loss**, **trade count** and **total net result** alongside the win percentage.

### Five original accounts

| Key | Change |
|---|---|
| `original` | Standard window and early sale rules |
| `later` | Begin in minute eight and retain the early sale rules |
| `hold` | Standard window. Keep the original 3% entry feasibility screen, then hold for the official result. |
| `later_hold` | Start later and hold, with the same original feasibility screen |
| `hundred` | Original with only $100. A loss may leave too little for the next 100-contract buy. |

### Twenty-five comparisons

[Trial definitions](../../src/kalshi_btc_lab/quiet_trials.py) specify these independent comparisons. The existing accounts keep the legacy order timing with 250 ms travel and a 4.5-second timeout, except where noted.

| Keys | Count | What changes |
|---|---:|---|
| `goal_1`, `goal_2`, `goal_3`, `goal_4`, `goal_5`, `goal_7` | 6 | Net sale targets of 1%, 2%, 3%, 4%, 5%, 7%. Keep the stop, timer and closing buffer. |
| `settle` | 1 | No gain target, sale timer or loss trigger. Wait for settlement. Unlike `hold`, this trial removes the 3% target from entry. |
| `timer_1`, `timer_3`, `timer_5` | 3 | No gain target. Sell after 1, 3 or 5 minutes. Retain the 20% loss rule and closing buffer. |
| `stop_only` | 1 | Wait for settlement unless the 20% loss rule triggers. |
| `stop_5`, `stop_10`, `stop_15` | 3 | Keep 3% target and time rules. Try to exit on a 5%, 10% or 15% loss. |
| `no_stop` | 1 | Keep target and time rules, remove loss trigger. |
| `lower_3`, `lower_7`, `lower_10` | 3 | Lower band and wider spread limit, then a 3%, 7% or 10% target. Compare with `lower_3` to isolate the target change. |
| `lower_settle` | 1 | Lower band with no gain target, exit timer or loss trigger. |
| `slow`, `half` | 2 | Separate stress controls. One delays orders to 1.5 seconds. The other allows half the displayed depth at each price. |
| `size_5`, `size_10`, `size_25`, `size_100` | 4 | $100 each. Apply the original full-size signal and attempt the named size. |

### Seven execution comparisons

These start together in `execution_v2.sqlite3`. Preserve the first version in `execution.sqlite3` separately. Its results stay outside these totals. Compare like-for-like starting dates.

| Keys | What changes |
|---|---|
| `exec_reference` | Same-start control with $2,000, 100 contracts and the legacy fill window |
| `exec_fast` | $2,000, 100 contracts, immediate-or-cancel at 250 ms without the simulated account check |
| `exec_check` | $2,000, 100 contracts. Wait 1.25 seconds and recheck before the 250 ms immediate-or-cancel buy. |
| `exec_5`, `exec_10`, `exec_25`, `exec_100` | $100 each, recheck first, then attempt 5, 10, 25 or 100 contracts |

An immediate order gets one chance at the continuous book at arrival, subject to the limit. The broker cancels the remainder. Sales skip the account recheck. A silence may require waiting for delayed observations before trusting the standing book. A restart or gap can make the arrival unknowable. An uncertain order releases its reservation and that observation is excluded from reliable comparisons. See [execution details](recipe-details.md#would-these-orders-fill-in-time).

## Why identical Fair test results can be correct

[Fair test copies](../../src/kalshi_btc_lab/lab_accounts.py) replace the original size and timing. Every solo copy receives the chosen budget and common quantity. It rechecks after 1.25 seconds and uses a 250 ms immediate-or-cancel order. `slow` uses 1.5 seconds of order travel and `half` uses half depth instead. A full solo panel always has 37 rows. Removing the two stress controls and collapsing equivalent entries gives **23 eligible families**.

- `hundred` collapses into `original` when given the same balance and size.
- All four `size_*` entries and all seven `exec_*` entries collapse into `goal_3`. Comparing their original cohorts instead shows the size and timing effects.
- `hold` retains the original eligibility check. `settle` does not. The two are different. The original recipe group also keeps its own entry evaluator.
- Stress rows remain visible but cannot be picked as slots or as the two primary recipes. The validation code rejects a challenge between members of one normalized family. Shared slots have their own cash, order priority and nominal quantities.

## Following a dollar through the simulator

[Economics](../../src/kalshi_btc_lab/economics.py) uses decimal arithmetic. [The broker](../../src/kalshi_btc_lab/paper_broker.py) checks the market's price grid and available depth. The opposite bid supplies a complementary ask. For example a No bid of 8¢ implies a Yes ask of 92¢. Walk each price level up to the order's limit. The best price alone cannot show what an entire order would cost.

The modeled single-fill taker charge is `0.07 × confirmed multiplier × quantity × price × (1 − price)`, rounded upward to a millionth of a dollar. A buy has negative signed revenue and a sale positive. Subtract the fee, round cash down to the balance precision, carry the rounding remainder per order and credit whole rebate increments up to the current gross fee. The default precision is $0.0001. Use the accumulator across split fills. A fee reconstructed from just the average price can differ.

For **seven contracts at $0.92, multiplier 1**, gross cost is $6.44, raw taker fee $0.036064 and aligned debit $6.4761. Selling all seven at $0.95 returns $6.6267 after costs, giving +$0.1506. A 3% target would require at least $6.670383 of net proceeds. A higher quote than the purchase price does not guarantee the desired return. Holding to a winning $1 settlement instead returns $7 and nets +$0.5239. A loss nets −$6.4761. No second trading fee applies to settlement in this simulator. Do not subtract fees twice.

A shared slot's preflight requirement includes `net_buy_cost(limit, size) + $0.01 + $0.0001 × size`. In the example this is $6.4868. Earlier confirmed purchases count toward the round cap after a sale too. Reservations reduce available funds while an order is pending. Once the buy is known, actual debits determine the remaining cap. Unallocated cash stays idle. A slot cannot borrow from another slot. The desk serializes attempts and prevents opposite exposure after a confirmed buy. A solo copy has its own balance and no shared cap.

## How Buy now or wait works

The [maker worker](../../src/kalshi_btc_lab/maker_worker.py) finds the first saved purchase attempt per recipe per round, including attempts that missed. It evaluates `settle` at seven contracts and `lower_settle` at three. Both can signal in one market. It starts at the first full eligible round and does not fund either side from a wallet.

- **Buy now** takes the available asks after 250 ms, limited by the permitted price and size. Hold filled contracts to settlement.
- **Wait** posts the highest current same-side bid after the same delay. A crossing order at arrival fails the post-only assumption. Count only eligible opposing volume after resting. Do not count one trade twice. End at ten seconds from the signal or the start of the last minute, whichever is first.
- **Sensitivity** uses 3- and 10-second waits under three queue models when a complete comparison is available. `front` assumes no orders ahead. `visible` starts with displayed size and can reduce the queue as displayed orders vanish. `keep` retains priority ahead through cancellations. The original paired history is separate from this newer breakdown.

The paired delta is waiting net minus immediate net, with the simulated maker trading fee set to zero and balance rounding still applied. Count missed winners, avoided losses, rejected offers and partial fills alongside fees. Known misses contribute zero, unknowns stay out. This is a sum over opportunities. It is not a funded equity curve. Queue position, cancellations and the market response to our own order remain estimates. See [the matching algorithm](../../src/kalshi_btc_lab/maker.py) and [tape reader](../../src/kalshi_btc_lab/maker_tape.py).

## Version and evidence checks

The catalog returned by `GET /api/practice/lab/status` gives `key`, `name`, `version`, `group`, `family`, `desk`, `hold`, entry minute, bounds and exit fields. Compare those fields with the saved run's catalog. The displayed name can change without changing a rule. The [plan digest](../../src/kalshi_btc_lab/lab_plan.py) also covers simulator modules and normalizes line endings. A changed digest can interrupt an open test. [Discovery](../../src/kalshi_btc_lab/discovery/design.py) separately hashes the research protocol. Preserve both identifiers and the image. Never combine historical rows solely because their labels match.
