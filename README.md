# Apex Odds · Bitcoin in 15-minute rounds

The practice dashboard collects Kalshi `KXBTC15M` prices and tries out rules with pretend money. **Current round** shows how the main last-minute check is doing. **Practice recipes** tracks new tests as prices arrive. **Past results** shows what might have happened using recorded prices. **More details** shows prices, rules and connection checks.

[Apex Live](apex_live/README.md) is a separate, optional app for real orders with a live round tile, up to four individually budgeted recipes and a shared round limit. It starts disconnected and stopped on first use. The practice dashboard has no access to its account key, funds or order controls. No practice result can automatically switch on real trading.

## Start an independent Practice lab

**[Practice handbook for owners and research agents](docs/practice/README.md)** · [Practice to-do list](docs/practice/TODO.md)

1. [Launch a private seven-service copy from GitHub](docs/practice/launch.md). The offline rehearsal uses generated credentials and synthetic data. Keep every project, image, container, port and data folder separate.
2. [Learn each dashboard page](docs/practice/dashboard.md), [explain a round that failed the five-second check](docs/practice/quote-coverage.md), [look up the 37 recipes and contract sizes](docs/practice/recipes.md) and [check how a Fair test works](docs/practice/interfaces.md#fair-test-requests).
3. [Reproduce a depth experiment](docs/practice/first-study.md) and [a second researcher's round-limit study](docs/practice/agent-study.md). Then [plan a new study and prepare evidence for human review](docs/practice/research.md).
4. [Configure an independent data source](docs/practice/launch.md#collecting-new-evidence) only when ready for ongoing collection. [Hosted analysts](docs/practice/analysts.md) are optional and can incur API charges. The statistical worker needs no AI account.

The repository also contains a separate real-money application. The independent Practice procedure exports just the files needed for Practice. Never copy a running installation's credentials or private data.

## Current Bitcoin round

The **Kalshi · Bitcoin 15m** tile is at the top of **Current round** and below the account table on **Practice recipes**. **Pop out** opens the same tile in its own resizable, signed-in window. It can stay open when you leave the dashboard. The standalone page is `/round`.

The countdown follows the market close time. The chart shows the Bitcoin index (BRTI) since this round opened. The dashed gold line marks the price to beat. The dollar gap compares the latest index price with that line. The 60-second average is a separate rolling figure. Up and Down show the current asking prices in cents per contract. These are read-only quotes.

While visible, the tile requests `GET /api/current-round` once a second. It reads the collector’s in-memory feed, using `since_ms` to include recent updates and late prices after the initial history. Missing seconds break the chart line. The tile clears old quotes and switches to the next market automatically. It never places an order.

## Automatic paper research

Open **Research** on the signed-in practice dashboard (`/#research`). The networkless worker runs with the browser closed. It screens recording quality, searches portfolios, fixes a challenger and compares it with a fixed seven-contract settlement recipe and idle cash. No setup or manual Fair Test slot is required. The first briefing can show a backlog while the service reads old rounds. An em dash means unknown. A weak or incomplete study can end without any demonstrated advantage.

These are local statistical tests with no AI API charges. There is no real account connection or automatic promotion. See the [research protocol and operations guide](PAPER_RESEARCH.md) for execution assumptions, timing, cash scenarios, limits and recovery.

Open **Settings** (`/#settings`) to turn each of the six hosted analysts on or off, or pause all calls while keeping those choices. **Research → Analysts** shares the same saved switches and includes morning briefings, comparisons and idea reviews. A new, unconfigured installation begins with no analysts selected. A returning installation reads its saved controls. The optional worker requires its own credentials, prices and budget. A switch shows the owner's choice. The latest result shows whether a provider actually answered. Analysts cannot change a figure, a verdict, a study or an order. See [controls and troubleshooting](docs/practice/analysts.md) and [the scheduling specification](PAPER_RESEARCH.md#optional-analysts).

## Five-Minute Favorites

Open **Five-minute favorites** (`/#favorites`) to see whether it pays to back the leader five minutes before a game closes. Twenty separate $100 paper wallets combine a minimum gap between Bitcoin and the price to beat ($150, $200, $250 or $300) with a share of available cash per game (5, 10, 25, 50 or 100 percent). Winnings compound. No wallet is topped up.

- **Forward test** starts by itself with the first full game after deployment. **History replay** works through every recorded game from before that point. Each has its own wallets and page view. Never add their results together.
- Sort all 20 combinations by any figure, compare returns by gap and share of cash, and open one to see its games. The page shows which combinations are ahead in both experiments after at least 30 settled games in each.
- The coverage panel counts every quarter hour, including games without a reliable price, signal or market record. Lost games never count as a win, a loss or $0.
- **Budget too small** means the wallet’s share could not buy one contract. **Bankrupt** means no cash and nothing left to settle. A balance under $1 can still buy a cheaper contract.
- **Copy evidence pack** prepares the figures for any AI analyst. It sends nothing and costs nothing.

The networkless `favorites` service never touches the 37 accounts, Fair tests or the automatic study. Paper fills can be better than real ones. See the [rules and limits](src/kalshi_btc_lab/favorites/README.md) and the [upgrade and rollback steps](deploy/proxmox-vm/README.md#add-five-minute-favorites).

## Fair tests and shared practice wallet

Open **Practice recipes** to sort the existing accounts by recent dollars, total profit, drop, fees per completed trade, activity or name. The time filters use market closes through the last 15-minute boundary. The new column covers the selected period. The other columns still show lifetime results. A short history can look better than a longer one.

1. Open **Fair tests → New test**. Type the practice amount you want to test once. Each of the 37 solo copies starts with that much. Each keeps its own gains, losses and remaining cash.
2. Set a common order size, choose a duration and pick a current recipe and challenger. The question is whether the challenger earns more after fees across mutually observed new rounds. Matching rules may give identical results. A one-day test ranks recipes without a challenge verdict. For a verdict, complete the full planned test of at least 7 days with at least 50 purchases per recipe on shared clean rounds and known results for both recipes in at least 90% of rounds.
3. Choose one to four slots. Type their allocations or use **Split budget evenly**. Pick a size per slot. These slots share one budget. Unassigned money stays unused. The optional round limit includes earlier purchases even if sold. Before buying, a slot checks that the order fits with fees and a rounding allowance of $0.01 plus $0.0001 per contract for split fills. Only actual purchase costs count against later orders.
4. Select **Start a practice test**. The new tests begin at the next 15-minute boundary with at least ten seconds to prepare. They continue while the browser is closed. You can finish early after a round or cancel a scheduled run. Tests ended early keep their history and receive no challenge verdict. Wait for settlement before starting another run. An unconfirmed result after 24 hours is recorded as unknown. Previous runs remain in **Saved tests**.
5. Check **All recipes**, **Shared wallet** and **Compare two**. Select a recipe name to see its round history. Known skips count as zero. Missing prices and pending results stay out of head-to-head comparisons. Actual simulated debits remain in the account, including debits on interrupted rounds. The time filter applies to the table. For saved tests, windows end at the last reported round. In the original recipe rankings, a no-trade zero requires clean observations for at least 90% of that window. Other panels use the full run.
6. In **Check a real trade**, select a matching slot and round. Enter the real result after fees, or select no purchase. This calculation stays in the browser. Never enter account credentials. No settings or orders travel between the two apps.

The networkless lab estimates a 1.25-second entry check and a quarter-second immediate-or-cancel order. It reuses the practice full-size eligibility screen, prices the configured size, accounts for partial fills and delays settlement. The slower and half-depth simulations are marked separately. Orders check in slot order and compete for the round limit. A confirmed purchase blocks the opposite side for the round. The model cannot know the actual exchange latency, placement in line, or effects of other participants.

**Fee test** also compares three and ten seconds at three estimated places in line. Only new signals with the same complete evidence enter this breakdown. The original two-arm history remains intact. All waiting estimates use the original simulated fee terms.

## Fee test

Open **Fee test** from the practice dashboard (`/#maker-test`). It updates every five seconds while visible. The first full round after setup starts the test. Nothing needs to be switched on. A recipe can go several rounds without trying to buy.

For each new buying signal, the test compares two ways to buy the same side and hold it until the official result. It uses seven contracts for **Wait for the result** and three for the lower-price version. It uses the first saved buy attempt from each of these practice recipes per round, including orders that failed to buy. The two recipes can both signal in the same round. The comparisons have no shared cash, no real orders and no effect on the existing 37 accounts.

* **Buy now** tries to buy at the prices available after a quarter of a second. It keeps the original recipe’s maximum buy price.
* **Wait up to 10 seconds** offers the highest current buying price on that side. The same travel time applies. An offer that would buy immediately on arrival is rejected. Otherwise, the test counts the orders ahead of us, then looks for sales from the other side that could reach us. The line shrinks when buyers leave. A seller who reaches our price after the offer is resting can also fill it. We count only observed volume and avoid counting the same sale twice. The offer ends ten seconds after the signal or at the start of the last minute, whichever comes first. There is no second try.

Read **Net difference after fees** first. A positive value means waiting came out ahead in the finished comparisons. A missed purchase contributes $0, so the total includes both winners we missed and losses we avoided. A partial purchase counts only the amount that filled. Unknown prices, missing evidence and unconfirmed results do not count as zero. Check the number of finished comparisons, exclusions and missed wins alongside the fees.

This is a simulation. The test assumes the standard taker calculation, $0 maker trading fees and the practice engine's balance rounding. Public trades cannot establish exact queue priority, cancellations or what other participants would have done. Actual fees and results can differ. The result measures independent opportunities and does not represent an account balance.

The networkless `maker` service reads existing practice decisions, prices and results read-only. It keeps its start and pairs in `maker/maker.sqlite3` under the data root. Only its summary directory is mounted into the dashboard. The signed-in dashboard reads `GET /api/practice/maker`. Preserve the maker directory across restarts. See the [practice upgrade guide](deploy/proxmox-vm/README.md) for setup and rollback.

## Quiet market practice recipes

**Practice recipes** opens on **Show all 37 accounts**. The table lists the first five accounts, 25 recipe comparisons and seven current order timing tests. Each account appears once, even when it serves as the reference for several filters. Check starting cash and days traded before comparing profit. The groups began at different times. Use **What do you want to compare?** to focus on any group.

“Quiet market · Original” is the previous “Sub-Penny Quiet Theta (3m–14m Window)”. Each test tries to buy 100 contracts once in a round. It looks for a calm market with a best asking price of 90.5–95.8¢ and enough buyers and sellers. All five use the original price, depth and fee checks.

| Recipe | Starting cash | Minutes to buy | When to sell |
| --- | ---: | --- | --- |
| Original | $2,000 | 3–14 | Try to sell early |
| Start later | $2,000 | 8–14 | Try to sell early |
| Wait for the result | $2,000 | 3–14 | Wait for settlement |
| Start later and wait | $2,000 | 8–14 | Wait for settlement |
| Original with $100 | $100 | 3–14 | Try to sell early |

The early sale rule aims for a 3% gain or tries to exit at a 20% loss. It also tries to sell after five minutes or with 15 seconds left, whichever comes first. Prices can move before a sale. A single loss can leave the small account unable to afford 100 contracts. Cash is never automatically replenished.

These are independent balances and order histories in a separate database. They share the same rounds, so their results can move together. Compare each timing change with the matching exit rule after at least 30 separate trading days. Check profit after fees, missed orders, losses, and the largest drop from a high. The $100 test checks affordability. It supplies no extra independent evidence for the original rule.

The networkless `quiet` service reads the collector's recorded WebSocket snapshots and deltas and opens the collector database read-only. It starts new buys only from the next full round after startup. Practice orders use a 250 ms delay and 4.5 second timeout. The authenticated `GET /api/practice` reads only a published summary. Technical recipe IDs, original strategy code and historical data are unchanged.

## Compare 25 new Quiet Theta recipes

Choose **All 25 new tests** to see just these comparisons. The original five accounts keep their history. All 25 new accounts start together. The four size tests get $100 in pretend money each. The other 21 get $2,000 each. A new copy of the original 3% recipe appears in several views for comparison and counts only once. Nothing in this group can start real trading.

| Question | What changes | New accounts |
| --- | --- | ---: |
| How long can $100 last? | Wait for the same full-size buying signal, then buy 5, 10, 25 or 100 contracts. No refills or automatic resizing | 4 |
| Which profit goal works best? | Try to sell after a gain of 1%, 2%, 3%, 4%, 5% or 7% after fees | 6 |
| What if we drop the profit goal? | Sell after 1, 3 or 5 minutes, wait for the result unless down 20%, or always wait for the result | 5 |
| Should we sell sooner when losing? | Keep the 3% goal and try to sell at a loss of 5%, 10% or 15%, or remove the loss limit | 4 |
| Can a lower price leave room for more profit? | Buy at 85–89¢ with a gap of at most 1¢ between buyers and sellers. Try for 3%, 7%, 10% or wait for the result | 4 |
| Do slower orders or fewer contracts change the result? | Give the original 3% recipe a 1.5-second order delay or let it fill at most half the posted quantity per price | 2 |

Unless a row says otherwise, use the original 3–14 minute entry, 100 contracts, 20% loss trigger, five-minute sale deadline and 15-second closing buffer. Timed sales keep the loss trigger and closing buffer. Waiting for the result has no timer. The two unconditional waits have no loss trigger either. All sales are attempts. Prices, partial fills and costs can change the result.

Each fixed goal must be reachable at an allowed sale price after fees before that recipe tries to buy. For example, at the usual minimum 90.5¢, buying 100 contracts costs about $91.10 with the current fee model. Making 10% would require over $100, even though the maximum payout is $100. The lower-price group has its own 3% comparison because it buys different opportunities.

Check both the total profit after fees and the difference on matching purchases. The latter includes only finished trades with the same round, order time, side, quantity and purchase cost. A missing match is unknown. The detail view counts actual gains at or above the goal separately from attempts to sell. Shared trades provide correlated results. Treat early leaders as exploratory and check them again on fresh rounds before drawing conclusions.

The independent `comparisons` service publishes a summary at authenticated `GET /api/practice/comparisons`. Its account database is separate from the first five accounts. A restart recovers balances and open trades, then waits for the next full round before buying again.

## Would these orders fill in time?

Choose this group under **Practice recipes** to compare seven paper accounts. Version 2 starts all seven together, including a fresh control, in `execution_v2.sqlite3`. The first version's results remain in `execution.sqlite3` and are excluded from the new totals. The first five and the 25 earlier comparisons keep their recipes, balances, IDs and start dates. The comparison API keeps the earlier 25 in `accounts`, returns the seven in `execution` and identifies this group with `execution_version: 2`.

| Starting cash | Contracts | What happens |
|---|---|---|
| $2,000 | 100 | A fresh copy of the original practice rules allows up to 4.5 seconds for fills. |
| $2,000 | 100 | A limit order gets one chance to fill after 250 ms. Any remainder is canceled. |
| $2,000 | 100 | Wait 1.25 seconds for simulated account checks, recheck the signal and then allow 250 ms for the order. |
| $100 each | 5, 10, 25 or 100 | Repeat the recheck test at four purchase sizes using the same initial 100-contract screen. |

Immediate orders cap purchases at the chosen price and use the lowest bid needed for the available sale quantity as a floor. Each gets one chance against the last continuous order book observed by its simulated arrival, including changes inside a batch. During silence the reader allows 1.5 seconds for delayed observations before using the standing price. A restart, a gap or a stale price can make arrival uncertain. The account releases the reservation and assumes no fill. The details identify these orders separately and comparisons exclude those rounds for that account.

An expired check starts over on a valid signal. A changed or lost signal can count as a failed check. The 1.25-second check applies only to purchases. All immediate sales use a 250 ms delay. After a partial sale for profit the remaining sale must still meet the target for the whole trade, unless a loss or time rule applies. The earlier practice accounts and the new control retain their original sale rules. These delays are assumptions. Real queue position, checks, fees, network timing and fills can differ. None of these accounts sends a real order.

**Missed buys** counts confirmed attempts that bought nothing. **At risk** is purchase cost including fees still unrecovered after sales, floored at zero. Reservations for pending purchases are separate. Paired results include zero for a missed buy. The seven accounts compare attempts in the same round and direction because checks change the time. Other groups also require the same order time. These comparisons can mix different sizes and prices.

Details also show the number and net result of finished rounds where just one account tried to buy, in either direction. They group the other account's skips by cash, changed signal or other and unknown reasons. Cash takes precedence if both happened. The individual skip counters can include both. An open attempt, different side or unknown price still counts as an attempt. Such rounds cannot be mistaken for a skipped opportunity.

The price summary shows delays, missing sequences, reconnects, incomplete rounds and time without a usable price. A wait can also mean a quiet market. The last 96 observed rounds can span more than a day. The collector requests a new snapshot after two batches over 1.5 seconds old or five seconds of silence in an active market. It counts the causes separately and increases repeated retry delays from 150 ms to at most 2.4 seconds. Five seconds of fresh updates resets the delay.

Readers publish each eligible price boundary and withdraw invalid signals. After a gap or connection change, they rebuild recent observations and retain earlier high bids. Even a delayed high bid can rule out a later purchase. A delayed price cannot trigger an order. A break of at least five seconds between usable prices across an interruption blocks new entries for the round. Existing positions can still use fresh prices to exit. A ledger error during processing, rollover or settlement marks the affected account unavailable for the round. Other accounts keep running. Record the release boundary when interpreting older results because these data quality changes affect all groups.

Keep the original 30 accounts unchanged. Review each after **at least 30 distinct UTC entry dates with completed trades**. Record any accounts that ran short of cash, their missed opportunities and their time in the experiment. Freeze candidates and comparison rules before checking new, unseen rounds. Compare net results, drawdowns, worst losses, skipped and unfilled purchases, and performance during price interruptions. Count shared rounds once when evaluating independent evidence. A promising practice result never enables live trading.

## Practice dashboard security

- **Hardened HTTP & Auth**: Strict `Content-Security-Policy` (`default-src 'self'`, zero `'unsafe-inline'`), `scrypt`-verified login, HMAC-SHA256-hashed `HttpOnly` session cookies, per-session CSRF tokens, IP lockout rate limiting, and `DynamicTrustedProxyMiddleware` (`TRUSTED_PROXY` + `TRUSTED_PROXY_COUNT`) for lazy reverse-proxy DNS resolution (e.g. Docker `caddy`).

## Empirical Phase A–C Findings & Phase D (`exp_004`) Fair-Value Engine

- **Phases A–C** examined a `+3%` early-exit target on previously recorded `KXBTC15M` order books. In the archived sample, fees erased the apparent benefit of the simple mid-price rule. The simulator applies `0.07 * mult * C * P * (1 - P)` with fee and order rounding on entry and on any early taker exit. Settlement has no extra modeled exit fee. These sample observations do not predict future performance.
- **Empirically Reconciled Settlement Rule**: Verified directly against `40/40` audited official `KXBTC15M` settlements (`$0.00` error) that contracts settle on the 60-second simple average of 1-second CF Benchmarks `BRTI` ticks over the half-open window `[T - 60s, T)`.
- **Phase D Shadow Experiment (`exp_004_brti_fair_value_settlement_hold`)**: Registered in `src/kalshi_btc_lab/fair_value.py`, `src/kalshi_btc_lab/coordinator.py`, and `research/kalshi_research/FAIR_VALUE_SETTLEMENT_PROTOCOL.md`:
  - **Final-Minute WS-Only Gate**: Evaluates strictly inside the final 60 seconds (`15 <= k <= 57` locked 1-second `BRTI` ticks in `FAIR_VALUE_SETTLEMENT_POLICY`, `seconds_to_close` in `[max(2.5s, latency + 2.0s), 46.0s]`) using live authenticated WebSocket L2 (`ws_stream` only, no REST fallback) and 1-second `BRTI` ticks.
  - **Fail-Closed Guards**: Requires dynamically confirmed series `fee_multiplier` via `GET /series/KXBTC15M` (failing closed if unconfirmed or `> 10x`), weekday US macro announcement blackout windows (`08:25–08:35`, `09:55–10:05`, `13:55–14:40 ET` for CPI, FOMC, NFP, etc.), and 1s/5s `BRTI` jump-shock filters.
  - **Fair-Value Bounds & Hold-by-Default**: Computes conservative dual-horizon Student-$t_3$ / Gaussian fair-value bounds (`p_lo` / `p_hi`) over the remaining `60 - k` unlocked ticks; requires ask inside `$0.5500–$0.9850` (`spread <= $0.0060`) with conservative net edge `p_lo - c >= 0.40%` (`0.0040`), holds toward `$0`-fee settlement by default, and opportunistically exits early via `IOC` only when live net bid proceeds exceed `p_hi + 0.0020`.
  - **Harm-Stop & Anytime-Valid Gate**: Enforces a durable SQLite **3-loss-in-first-100-completions** safety latch (`experiment_safety_latches`) and a **30-distinct-UTC-day** anytime-valid supermartingale / e-process / Ville mixture qualification gate (`<= 20%` single-day episode share, `+1`-loss catastrophe survival), with `auto_promote_live = False` permanently enforced.

## Practice app scope and storage

- **Market scope**: `KXBTC15M` only (hard-enforced in `LabConfig` and `allowed_kalshi_url`).
- **Feed boundary**: Kalshi public REST + optional authenticated Kalshi WebSockets (`orderbook_delta`, `trade`, `cfbenchmarks_value:BRTI`). Outside exchanges and cross-venue signals are disabled and blocked.
- **Execution mode**: Strictly `paper_readonly`. No live order submission, portfolio mutation, deposit, or withdrawal endpoints exist or are permitted.
- **Exact economics**: `Decimal` arithmetic (`$0.0001` direct precision, `$0.000001` fee precision, dynamic `price_ranges`, per-order fee rounding accumulator, depth-walking liquidation checks).
- **Archival** uses per-market Parquet partitions, six hours of hot BRTI history, a 12-hour hot trade receipt index and cold deduplication. Keep the original receipts, export manifests, journals and all worker data. Measure actual growth on the host. A small hot index does not limit archive size.
- **Sample separation**: Model evaluations, submitted paper orders, fills, contracts, completed episodes, and distinct markets are tracked in separate counters.

## Local verification and deployment

The [verification runbook](docs/practice/maintenance.md) documents Python 3.12, the Node dependency, the optional archive fixture and the browser tests. Use the [standalone launch procedure](docs/practice/launch.md) for a private copy and the [configuration reference](docs/practice/interfaces.md) for command options and routes. The base manifest specifies a fixed collector name and image tag. Use the instance overrides before starting a second copy.

The [operations guide](docs/practice/operations.md) covers owner access, health, data ownership, updates and [a tested backup and restore](docs/practice/operations.md#backup-and-restore). The [public VM runbook](deploy/proxmox-vm/README.md) applies to a separately authorized public deployment. A documentation update requires no application restart.
