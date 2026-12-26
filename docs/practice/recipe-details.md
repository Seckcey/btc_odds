# Recipe details

[Handbook](README.md) · [Every page](dashboard.md) · [All 33 recipes](recipes.md) · [Research workflow](research.md)

This is the long explanation behind the numbers on **Compare**. You don't need it to run a copy or to test a recipe. Read it before you draw a conclusion from a result.

## Automatic paper research

Open **Research** (`/research`). The networkless worker runs with the browser closed. It screens recording quality, searches portfolios, fixes a challenger and compares it with a fixed seven-contract settlement recipe and idle cash. No setup or manual Fair Test slot is required. The first briefing can show a backlog while the service reads old rounds. A dash means unknown. A weak or incomplete study can end without any demonstrated advantage.

These are local statistical tests with no AI API charges. There is no real account connection or automatic promotion. See the [research protocol and operations guide](../../PAPER_RESEARCH.md) for execution assumptions, timing, cash scenarios, limits and recovery.

Open **Settings** (`/settings`) to turn each of the six hosted analysts on or off, or pause all calls while keeping those choices. **Research** shows their morning comments, comparisons and idea reviews. A new, unconfigured installation begins with no analysts selected. A returning installation reads its saved controls. The optional worker requires its own credentials, prices and budget. A switch shows the owner's choice. The latest result shows whether a provider actually answered. Analysts cannot change a figure, a verdict, a study or an order. See [controls and troubleshooting](analysts.md) and [the scheduling specification](../../PAPER_RESEARCH.md#optional-analysts).

## Five-Minute Favorites

Open **Compare → Five-minute favorites** (`/compare/favorites`) to see whether it pays to back the leader five minutes before a game closes. Twelve separate $100 paper wallets combine a minimum gap between Bitcoin and the price to beat ($150, $250 or $300) with a share of available cash per game (5, 10, 25, 50 or 100 percent, and only 5 or 10 at $150). Winnings compound. No wallet is topped up.

- **New games** starts by itself with the first full game after deployment. **Older recorded games** works through every recorded game from before that point. Each has its own wallets and page view. Never add their results together.
- The first table compares returns by gap and share of money. The second lists all 12 accounts. Open one to see its games. The page says which combinations are ahead in both experiments after at least 30 finished games in each. To sort them by any figure, use **Compare → Everything**.
- **Why some games were left out** counts every quarter hour without a reliable price, signal or market record. Lost games never count as a win, a loss or $0.
- **Too little money left to buy** means the account's share could not buy one contract. **Out of money** means no cash and nothing left to settle. A balance under $1 can still buy a cheaper contract.
- **Download the evidence** prepares the figures for any AI analyst. It sends nothing and costs nothing.

The networkless `favorites` service never touches the other accounts, Fair tests or the automatic study. Paper fills can be better than real ones. See the [rules and limits](../../src/kalshi_btc_lab/favorites/README.md).

## Cheap leaders

Open **Compare → Cheap leaders** (`/compare/value`) to see whether it pays to buy the leading side when it costs less than it seems to be worth. Seventeen $2,000 paper accounts trust the same estimate and differ in what else they want to see. [Every rule, reason and check](recipes.md#cheap-leaders).

- **It starts by itself** with the first full game after the install. There are no accounts on older games.
- **The card at the top** shows the current game after its last full minute: who leads, what that side costs, the app's two estimates and which recipes want to buy.
- **A game counts once,** however often a recipe bought in it. A try that bought nothing is **missed** and stays in the list with its reason.
- **Compare with Yardstick first.** It buys every cheap leader. A recipe that does worse over the same weeks adds nothing with its extra conditions.
- **They are not seventeen separate clues.** One wrong estimate can cost all of them money in the same game.
- **Why some minutes were left out** counts every minute without usable prices. Those can be the fast ones.

The networkless `value` service reads only the recordings and writes only `data/value`. `value/wallets.db` holds every judged minute, every purchase and every result, and the database refuses later changes. A decision is saved there before anybody can see it. Never delete the file. The reports beside it are `results.json`, one file per recipe in `recipes/` and `now.json` with the last decision, which Apex Live reads.

**If its rules change,** the service refuses the old accounts instead of mixing two experiments. Keep the old folder and start a new one.

## Fair tests and shared practice wallet

Open **Compare** to rank the [four recipes for calm prices](recipes.md#when-prices-are-calm) by money made after fees over a day, a week or since they started. Only games that all of them could see count. These four are also the recipes of a Fair test.

1. Open **Compare → Fair test → Start a Fair test**. Type the pretend money once. Each of the four solo copies starts with that much. Each keeps its own gains, losses and remaining cash.
2. Set a common order size, choose a duration and pick a current recipe and challenger. The question is whether the challenger earns more after fees across mutually observed new rounds. A one-day test ranks recipes without a challenge verdict. For a verdict, complete the full planned test of at least 7 days with at least 50 purchases per recipe on shared clean rounds and known results for both recipes in at least 90% of rounds.
3. Choose one to four slots. The form splits the money evenly, and you can change each share. Pick a size per slot. These slots share one budget. Unassigned money stays unused. The optional round limit includes earlier purchases even if sold. Before buying, a slot checks that the order fits with fees and a rounding allowance of $0.01 plus $0.0001 per contract for split fills. Only actual purchase costs count against later orders.
4. Select **Start the Fair test**. The new tests begin at the next 15-minute boundary with at least ten seconds to prepare. They continue while the browser is closed. You can finish early after a round or cancel a scheduled run. Tests ended early keep their history and receive no challenge verdict. Wait for settlement before starting another run. An unconfirmed result after 24 hours is recorded as unknown. Earlier runs stay under **Saved tests**.
5. The answer is at the top, then your shared setup, then **How every recipe did in this test**. Select a recipe name to see its games. Known skips count as zero. Missing prices and pending results stay out of head-to-head comparisons. Actual simulated debits remain in the account, including debits on interrupted rounds. The time filter applies to the table. For saved tests, windows end at the last reported round. An old test also shows recipes that the app no longer has, as **Removed recipe**.
6. In **Check a real trade**, select a matching slot and round. Enter the real result after fees, or select no purchase. This calculation stays in the browser. Never enter account credentials. No settings or orders travel between the two apps.

The networkless lab estimates a 1.25-second entry check and a quarter-second immediate-or-cancel order. It reuses the practice full-size eligibility screen, prices the configured size, accounts for partial fills and delays settlement. Orders check in slot order and compete for the round limit. A confirmed purchase blocks the opposite side for the round. The model cannot know the actual exchange latency, placement in line, or effects of other participants.

## Buy now or wait

Open **Compare → Buy now or wait** (`/compare/wait`). It updates every 15 seconds while visible. The first full game after setup starts the test. Nothing needs to be switched on. A recipe can go several rounds without trying to buy.

For each new buying signal of **Wait for the result**, the test compares two ways to buy the same side and hold it until the official result. It uses seven contracts and the first saved buy attempt of each round, including orders that failed to buy. The comparison has no cash of its own, no real orders and no effect on the practice accounts.

* **Buy now** tries to buy at the prices available after a quarter of a second. It keeps the original recipe’s maximum buy price.
* **Wait up to 10 seconds** offers the highest current buying price on that side. The same travel time applies. An offer that would buy immediately on arrival is rejected. Otherwise, the test counts the orders ahead of us, then looks for sales from the other side that could reach us. The line shrinks when buyers leave. A seller who reaches our price after the offer is resting can also fill it. We count only observed volume and avoid counting the same sale twice. The offer ends ten seconds after the signal or at the start of the last minute, whichever comes first. There is no second try.

The top of the page says which side is ahead after fees. Each number is waiting minus buying now, so a positive one means waiting came out ahead in the finished comparisons. A missed purchase contributes $0, so the total includes both winners we missed and losses we avoided. A partial purchase counts only the amount that filled. Unknown prices, missing evidence and unconfirmed results do not count as zero. Check the number of finished comparisons, exclusions and missed wins alongside the fees.

**What if the wait or the place in line were different?** also compares three and ten seconds at three estimated places in line. Only new signals with the same complete evidence enter it. All waiting estimates use the original simulated fee terms.

This is a simulation. The test assumes the standard taker calculation, $0 maker trading fees and the practice engine's balance rounding. Public trades cannot establish exact queue priority, cancellations or what other participants would have done. Actual fees and results can differ. The result measures independent opportunities and does not represent an account balance.

The networkless `maker` service reads existing practice decisions, prices and results read-only. It keeps its start and pairs in `maker/maker.sqlite3` under the data root. Only its summary directory is mounted into the dashboard. The signed-in dashboard reads `GET /api/practice/maker`. Preserve the maker directory across restarts.

## The four accounts for calm prices

**Compare → Everything** lists all 33 practice accounts: these four, the 12 five-minute favorites and the 17 cheap leaders. Check the starting money and the days traded before you compare profit, because the groups began at different times.

Each of the four looks for a calm market with a best asking price of 90.5–95.8¢ and enough buyers and sellers. It tries to buy 100 contracts once in a round, from its own $2,000. [Their entry checks](recipes.md#when-prices-are-calm).

| Recipe | Minutes to buy | When to sell |
| --- | --- | --- |
| Original, then wait | 3–14 | Wait for settlement |
| Start later, then wait | 8–14 | Wait for settlement |
| Wait for the result | 3–14 | Wait for settlement |
| Aim for 3%, no loss limit | 3–14 | Try to sell at a gain of 3% after fees, after five minutes or with 15 seconds left |

The first two buy only where a 3% gain after fees is still possible, although they never sell early. **Wait for the result** drops that condition. The last one keeps it and needs it. For example, at the usual minimum of 90.5¢, buying 100 contracts costs about $91.10 with the current fee model. None of them has a loss limit, so a wrong pick can cost the whole purchase. Prices can move before a sale. Cash is never automatically replenished.

These are independent balances and order histories. They share the same rounds, so their results can move together. Compare them after at least 30 separate trading days. Check profit after fees, missed orders, losses, and the largest drop from a high.

The networkless `quiet` service runs the first two accounts and `comparisons` the other two. Each has its own database. They read the collector's recorded WebSocket snapshots and deltas and open the collector database read-only. They start new buys only from the next full round after a start. Practice orders use a 250 ms delay and 4.5 second timeout. A restart recovers balances and open trades. The authenticated `GET /api/practice` and `GET /api/practice/comparisons` read only published summaries. Records of accounts that the app no longer has stay in these databases, and nothing reads them.

## What happens when prices are missing

Readers publish each eligible price boundary and withdraw invalid signals. After a gap or connection change, they rebuild recent observations and retain earlier high bids. Even a delayed high bid can rule out a later purchase. A delayed price cannot trigger an order. A break of at least five seconds between usable prices across an interruption blocks new entries for the round. Existing positions can still use fresh prices to exit. A ledger error during processing, rollover or settlement marks the affected account unavailable for the round. Other accounts keep running. Record the release boundary when interpreting older results because these data quality changes affect all groups.

Review each account after **at least 30 distinct UTC entry dates with completed trades**. Record any accounts that ran short of cash, their missed opportunities and their time in the experiment. Freeze candidates and comparison rules before checking new, unseen rounds. Compare net results, drawdowns, worst losses, skipped and unfilled purchases, and performance during price interruptions. Count shared rounds once when evaluating independent evidence. A promising practice result never enables live trading.

## How the website is protected

- **Pages and sign-in**: Strict `Content-Security-Policy` (`default-src 'self'`, zero `'unsafe-inline'`), `scrypt`-verified login, HMAC-SHA256-hashed `HttpOnly` session cookies, per-session CSRF tokens, IP lockout rate limiting, and `DynamicTrustedProxyMiddleware` (`TRUSTED_PROXY` + `TRUSTED_PROXY_COUNT`) for lazy reverse-proxy DNS resolution (e.g. Docker `caddy`).

## Earlier findings and the final-minute experiment

- **Phases A–C** examined a `+3%` early-exit target on previously recorded `KXBTC15M` order books. In the archived sample, fees erased the apparent benefit of the simple mid-price rule. The simulator applies `0.07 * mult * C * P * (1 - P)` with fee and order rounding on entry and on any early taker exit. Settlement has no extra modeled exit fee. These sample observations do not predict future performance.
- **Empirically Reconciled Settlement Rule**: Verified directly against `40/40` audited official `KXBTC15M` settlements (`$0.00` error) that contracts settle on the 60-second simple average of 1-second CF Benchmarks `BRTI` ticks over the half-open window `[T - 60s, T)`.
- **Phase D Shadow Experiment (`exp_004_brti_fair_value_settlement_hold`)**: Registered in `src/kalshi_btc_lab/fair_value.py`, `src/kalshi_btc_lab/coordinator.py`, and `research/kalshi_research/FAIR_VALUE_SETTLEMENT_PROTOCOL.md`:
  - **Final-Minute WS-Only Gate**: Evaluates strictly inside the final 60 seconds (`15 <= k <= 57` locked 1-second `BRTI` ticks in `FAIR_VALUE_SETTLEMENT_POLICY`, `seconds_to_close` in `[max(2.5s, latency + 2.0s), 46.0s]`) using live authenticated WebSocket L2 (`ws_stream` only, no REST fallback) and 1-second `BRTI` ticks.
  - **Fail-Closed Guards**: Requires dynamically confirmed series `fee_multiplier` via `GET /series/KXBTC15M` (failing closed if unconfirmed or `> 10x`), weekday US macro announcement blackout windows (`08:25–08:35`, `09:55–10:05`, `13:55–14:40 ET` for CPI, FOMC, NFP, etc.), and 1s/5s `BRTI` jump-shock filters.
  - **Fair-Value Bounds & Hold-by-Default**: Computes conservative dual-horizon Student-$t_3$ / Gaussian fair-value bounds (`p_lo` / `p_hi`) over the remaining `60 - k` unlocked ticks; requires ask inside `$0.5500–$0.9850` (`spread <= $0.0060`) with conservative net edge `p_lo - c >= 0.40%` (`0.0040`), holds toward `$0`-fee settlement by default, and opportunistically exits early via `IOC` only when live net bid proceeds exceed `p_hi + 0.0020`.
  - **Harm-Stop & Anytime-Valid Gate**: Enforces a durable SQLite **3-loss-in-first-100-completions** safety latch (`experiment_safety_latches`) and a **30-distinct-UTC-day** anytime-valid supermartingale / e-process / Ville mixture qualification gate (`<= 20%` single-day episode share, `+1`-loss catastrophe survival), with `auto_promote_live = False` permanently enforced.

## Scope and storage

- **Market scope**: `KXBTC15M` only (hard-enforced in `LabConfig` and `allowed_kalshi_url`).
- **Feed boundary**: Kalshi public REST + optional authenticated Kalshi WebSockets (`orderbook_delta`, `trade`, `cfbenchmarks_value:BRTI`). Outside exchanges and cross-venue signals are disabled and blocked.
- **Execution mode**: Strictly `paper_readonly`. No live order submission, portfolio mutation, deposit, or withdrawal endpoints exist or are permitted.
- **Exact economics**: `Decimal` arithmetic (`$0.0001` direct precision, `$0.000001` fee precision, dynamic `price_ranges`, per-order fee rounding accumulator, depth-walking liquidation checks).
- **Archival** uses per-market Parquet partitions, six hours of hot BRTI history, a 12-hour hot trade receipt index and cold deduplication. Keep the original receipts, export manifests, journals and all worker data. Measure actual growth on the host. A small hot index does not limit archive size.
- **Sample separation**: Model evaluations, submitted paper orders, fills, contracts, completed episodes, and distinct markets are tracked in separate counters.

