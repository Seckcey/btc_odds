# The 33 recipes

[Handbook](README.md) · [Every page](dashboard.md) · [Recipe details](recipe-details.md) · [Run a comparison](research.md)

Every recipe has a practice account of its own with pretend money. **Compare → Everything** lists all 33. Apex Live offers the same ones, because both apps read the same files.

| Group | Recipes | Starts with | Buys | Sells |
|---|---:|---:|---|---|
| [Cheap leaders](#cheap-leaders) | 17 | $2,000 | At the end of a minute, when the leading side costs less than it seems to be worth | Never. It waits for the result. |
| [Five-minute favorites](#five-minute-favorites) | 12 | $100 | Once, five minutes before the close | Never. It waits for the result. |
| [When prices are calm](#when-prices-are-calm) | 4 | $2,000 | Once, at 90.5¢ to 95.8¢, while prices hardly move | One of the four aims for 3%. The others wait for the result. |

The names in `code` are the recipe **keys**. Scripts, Fair test plans and saved reports use them. A name on a page can change. A key can't, and it always stands for the same rule. A recipe that is no longer in the app shows as **Removed recipe** in old tests.

## Cheap leaders

The `value` program looks at the game when each of its first 13 minutes ends. The leading side is the one whose price is above 50¢. The program works out how likely that side is to win, from how far Bitcoin is past the price to beat and how fast it moves. Then it compares this chance with the price. [Its code](../../src/kalshi_btc_lab/value/recipes.py) holds the exact rules. **Compare → Cheap leaders** shows what it thinks of the current game.

### When a leader is cheap

| Word | Meaning |
|---|---|
| The app's own estimate | The chance that the leader wins. It comes from Bitcoin's moves in the last 5, 15, 60 and 240 minutes and from how busy this time of the week usually is. It knows no Kalshi price. |
| The second estimate | The same from the last 5 and 15 minutes alone |
| Worth | The market's price counts for 70% and the app's own estimate for 30%. |
| Discount | How far **both** estimates are above the price to buy |
| **Cheap** | Minute 1 to 9, a price of 80¢ to 98.5¢, and worth at least 0.5¢ more than the price and the fee, or a discount of at least 3¢ |

No recipe buys while the buying and the selling price are more than 2¢ apart. The numbers behind the estimate were learned once from Bitcoin prices and never change while the accounts run.

### The seventeen recipes

"Spends" is the share of the account for one game. An open position counts at what it cost.

| Key | Name | Buys when | Spends |
|---|---|---|---:|
| `yardstick` | Yardstick | The leader is cheap. Nothing else is checked, so the others have to beat it. | 1.5% |
| `second_opinion` | Second opinion | Minute 1 to 9, 80¢ to 98.5¢, worth at least 1¢ more than its price and the fee | 2% |
| `cautious_opinion` | Cautious opinion | The same minutes and prices. The market's price counts for 85%, and it is still worth at least 0.3¢ more. | 2.5% |
| `big_discount` | Big discount | Minute 1 to 8, 80¢ to 98.5¢, a discount of at least 7¢ | 2.5% |
| `paused_price` | Paused price | Cheap, **stopped rising** and **new lead** | 2.5% |
| `cheap_and_paused` | Cheap and paused | Cheap now and two or more minutes ago, **stopped rising** | 2.5% |
| `still_cheap` | Still cheap | Cheap now and two or more minutes ago, **new lead** | 2.5% |
| `four_reasons` | Four reasons | Cheap, with at least four of the six reasons | 3% |
| `five_reasons` | Five reasons | Cheap, with at least five of the six reasons | 3% |
| `build_up` | Build-up | Cheap, with at least two reasons. It holds 0.75%, 1.5%, 2.25%, 3% or 3.5% in all for two to six reasons. | Up to 3.5%, in up to 4 buys |
| `in_thirds` | In thirds | Cheap, **new lead**. Again after two or more minutes if that is still true. | 1% each time, up to 3 times |
| `near_sure` | Near-sure, held | Minute 3 to 9, 90.1¢ to 98.5¢, worth its price and the fee, **good for two minutes** and **new lead** | 3% |
| `calm_leader` | Calm leader | Minute 3 to 9, 90.1¢ to 98.5¢, worth its price and the fee, no jump in the last two minutes | 4% |
| `eight_checks` | Eight checks | Minute 3 to 13, 80¢ to 98.5¢, with at least six of the eight checks | 4% |
| `weekend_shift` | Weekend shift | Cheap, on a weekend in New York, **good for two minutes** or **stopped rising** | 2.5% |
| `off_guard` | Off guard | Cheap, **market off guard** and **new lead**, and also **good for two minutes** or **stopped rising** | 2.5% |
| `seventies` | Seventies | Minute 1 to 9, 70¢ to 79.99¢, worth at least 1.5¢ more or a discount of at least 6¢, with at least three reasons | 1% |

### The six reasons

| Key | Name | True when |
|---|---|---|
| `held` | Good for two minutes | The same side led two minutes ago and was worth its price and the fee. |
| `paused` | Stopped rising | Its price is no higher than a minute ago. |
| `own_lead` | New lead | At the start of the game, Bitcoin had less than 30% of the lead that it has now. |
| `off_guard` | Market off guard | It is a weekend, or a time that is usually at least 30% busier than average, or a side that cost 80¢ or more after minute 8 lost one of the last two games, or Bitcoin has turned quiet after a jump. |
| `big_discount` | Big discount | The discount is at least 5¢, and it is worth at least 1¢ more than its price and the fee. |
| `calm` | No jump | Its price is less than 5¢ above its lowest bid of the last two minutes, or less than 8¢ above the lowest of the last four. |

### The eight checks

| Key | Name | Passes when |
|---|---|---|
| `calm` | No jump | Its price is less than 5¢ above its lowest bid of the last two minutes. |
| `chance` | Good chance | The app's own estimate is at least as high as the price. |
| `quiet_time` | Quiet time | This time of the week is usually at least 20% quieter than average. |
| `beats_last_hour` | Beats the last hour | The lead is as large as any move of the last hour that took as long as the time left. |
| `far_enough` | Far enough | The lead is at least 1.65 times the usual move for the time left, at the speed of the last 5, 15 and 60 minutes. |
| `never_weak` | Never weak | Its best bid was never below 60¢ since minute 1. |
| `picking_up` | Picking up | Bitcoin moves faster than in the last hour. |
| `overpriced` | Too much expected | In the last games, Bitcoin moved no more than the prices expected. This needs four usable games out of the last 16. |

A reason or check that nobody can test does not count. That can only make a recipe buy less.

### Money, orders and missing prices

- **One side per game, and no early sale.** All purchases of a game win or lose together, so they count as one trade.
- **Orders.** Each one arrives 250 ms after the end of the minute and takes only what is offered then, up to 1¢ above the price that the recipe saw and never above 99¢. The rest is canceled. The fee is the exchange's.
- **Nothing is traded late.** A minute that the program could not judge within five seconds is skipped. The page counts these minutes and says why.
- **A new copy waits about 3¼ hours.** The estimate needs 80% of the Bitcoin prices of the last four hours.
- **Judge them on new games only.** The rules came from past games, so the accounts start at zero with the first full game after the install. They trust the same estimate and see the same games. When it is wrong, many of them lose together.

Apex Live follows this program. It buys what the program decided for the last minute, with its own money. [How that works](../../apex_live/README.md#cheap-leaders).

## Five-minute favorites

Twelve accounts back the leader with exactly five minutes left, if Bitcoin is far enough from the price to beat. The key holds the gap in dollars and the share of the account's cash: `gap150_pct5`, `gap150_pct10`, and `gap250_` and `gap300_` with `pct5`, `pct10`, `pct25`, `pct50` or `pct100`. [What they do and how to read them](recipe-details.md#five-minute-favorites).

## When prices are calm

Four accounts buy 100 contracts at most once per game and start with $2,000. They are also the recipes for **Test a recipe** and the Fair test.

| Key | Name on the pages | Minutes to buy | Entry | Then |
|---|---|---|---|---|
| `hold` | Original, then wait | 3 to 14 | Only if a 3% gain after fees is still possible | Waits for the result |
| `later_hold` | Start later, then wait | 8 to 14 | The same | Waits for the result |
| `settle` | Wait for the result | 3 to 14 | Without that condition | Waits for the result |
| `no_stop` | Aim for 3%, no loss limit | 3 to 14 | Only if a 3% gain after fees is still possible | Sells at a 3% gain after fees, after five minutes, or with 15 seconds left |

All four share these entry checks. See [the policy](../../src/kalshi_btc_lab/walk_forward.py), [the book features](../../src/kalshi_btc_lab/features.py), [the first two recipes](../../src/kalshi_btc_lab/quiet.py) and [the other two](../../src/kalshi_btc_lab/quiet_trials.py). Each side is evaluated against a usable book.

| Check | Setting |
|---|---|
| Best ask on the chosen side | 90.5–95.8 cents |
| Spread | At most 0.8 cent |
| Available depth | At least 250 contracts across the top three bid levels. A full-size entry and liquidation audit prices 100 contracts. |
| Recent observations | At least 12 usable books in 60 seconds. Volatility at most 0.012, dip at most 0.010 and signed 30-second change at least zero, in price units. |
| Earlier high and entry friction | Earlier side bid strictly below 0.960 and estimated drag at most 0.045 |
| Time left | At least 60 seconds |

A sale is only an attempt. Prices, partial fills and fees can change the result, and a part that isn't sold stays open until the result. Each account has its own cash, broker and history. Nothing is refilled or borrowed.

**In a Fair test** every solo copy gets the chosen budget and the same number of contracts. It checks the price again after 1.25 seconds and then sends a 250 ms immediate-or-cancel order, as Live does. The entry checks above still price the full 100 contracts.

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

The practice accounts for calm prices always try 100 contracts, so repeated attempts can be compared. This is a choice in the experiment. Selling early has a different payoff. **Aim for 3%, no loss limit** seeks about $3 in profit per $100 committed, and it can still lose the whole purchase if Bitcoin turns. Compare **average net win**, **average net loss**, **trade count** and **total net result** alongside the win percentage.

## Following a dollar through the simulator

[Economics](../../src/kalshi_btc_lab/economics.py) uses decimal arithmetic. [The broker](../../src/kalshi_btc_lab/paper_broker.py) checks the market's price grid and available depth. The opposite bid supplies a complementary ask. For example a No bid of 8¢ implies a Yes ask of 92¢. Walk each price level up to the order's limit. The best price alone cannot show what an entire order would cost.

The modeled single-fill taker charge is `0.07 × confirmed multiplier × quantity × price × (1 − price)`, rounded upward to a millionth of a dollar. A buy has negative signed revenue and a sale positive. Subtract the fee, round cash down to the balance precision, carry the rounding remainder per order and credit whole rebate increments up to the current gross fee. The default precision is $0.0001. Use the accumulator across split fills. A fee reconstructed from just the average price can differ.

For **seven contracts at $0.92, multiplier 1**, gross cost is $6.44, raw taker fee $0.036064 and aligned debit $6.4761. Selling all seven at $0.95 returns $6.6267 after costs, giving +$0.1506. A 3% target would require at least $6.670383 of net proceeds. A higher quote than the purchase price does not guarantee the desired return. Holding to a winning $1 settlement instead returns $7 and nets +$0.5239. A loss nets −$6.4761. No second trading fee applies to settlement in this simulator. Do not subtract fees twice.

A shared slot's preflight requirement includes `net_buy_cost(limit, size) + $0.01 + $0.0001 × size`. In the example this is $6.4868. Earlier confirmed purchases count toward the round cap after a sale too. Reservations reduce available funds while an order is pending. Once the buy is known, actual debits determine the remaining cap. Unallocated cash stays idle. A slot cannot borrow from another slot. The desk serializes attempts and prevents opposite exposure after a confirmed buy. A solo copy has its own balance and no shared cap.

## How Buy now or wait works

The [maker worker](../../src/kalshi_btc_lab/maker_worker.py) finds the first saved purchase attempt of `settle` in each round, including attempts that missed, and evaluates it at seven contracts. It starts at the first full eligible round and does not fund either side from a wallet.

- **Buy now** takes the available asks after 250 ms, limited by the permitted price and size. Hold filled contracts to settlement.
- **Wait** posts the highest current same-side bid after the same delay. A crossing order at arrival fails the post-only assumption. Count only eligible opposing volume after resting. Do not count one trade twice. End at ten seconds from the signal or the start of the last minute, whichever is first.
- **Sensitivity** uses 3- and 10-second waits under three queue models when a complete comparison is available. `front` assumes no orders ahead. `visible` starts with displayed size and can reduce the queue as displayed orders vanish. `keep` retains priority ahead through cancellations. The original paired history is separate from this newer breakdown.

The paired delta is waiting net minus immediate net, with the simulated maker trading fee set to zero and balance rounding still applied. Count missed winners, avoided losses, rejected offers and partial fills alongside fees. Known misses contribute zero, unknowns stay out. This is a sum over opportunities. It is not a funded equity curve. Queue position, cancellations and the market response to our own order remain estimates. See [the matching algorithm](../../src/kalshi_btc_lab/maker.py) and [tape reader](../../src/kalshi_btc_lab/maker_tape.py).

## Version and evidence checks

The catalog returned by `GET /api/practice/lab/status` gives `key`, `name`, `version`, `hold`, the entry minute, the price bounds and the exit fields. Compare those fields with the saved run's catalog. The displayed name can change without changing a rule. The [plan digest](../../src/kalshi_btc_lab/lab_plan.py) also covers simulator modules and normalizes line endings. A changed digest can interrupt an open test. [Discovery](../../src/kalshi_btc_lab/discovery/design.py) separately hashes the research protocol. Preserve both identifiers and the image. Never combine historical rows solely because their labels match.
