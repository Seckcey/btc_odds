# Use every Practice screen

[Handbook](README.md) · [Launch](launch.md) · [Recipes](recipes.md) · [Interfaces](interfaces.md)

Start by confirming the header says **Practice only**. It shows the collection clock and feed badges. **Sign Out** revokes this dashboard session. A second browser tab can reuse the same cookie. Separate copies on the same hostname should use different browser profiles. Use the owner login on your own instance. An installation without sign-in omits Settings and analyst controls.

### What runs when the browser closes

| Feature | Starts or advances when | What can leave it quiet |
|---|---|---|
| Collector and dashboard | `collector` serves the page, polls public data and records available observations | Host or service stopped, configuration or storage error, provider outage |
| Last-minute check | The configured feed and policy meet the conditions below | Wrong time, no suitable book, no confirmed fees/index, eligibility filters, historical safety stop |
| 37 forward accounts | `quiet` and `comparisons` read new receipts | First partial round, missing feed, no signal, old or gapped observations, insufficient balance |
| Fair tests | `lab` is online and an owner starts a plan | No plan, scheduled start, interrupted version, finishing, unresolved results |
| Fee test | `maker` sees new qualifying signals | No signal, warm-up, missing evidence, unresolved pairing |
| Automatic research | `discovery` processes closed rounds in order | Catch-up, missing readers, load, storage, operator pause, protocol conflict |
| Five-Minute Favorites | `favorites` judges each new game live and replays recorded games beside it | First partial round, missing feed, no large enough gap, load, storage, operator pause of the replay, changed rules |
| Hosted analysts | An enabled, configured analyst becomes eligible for a batch | Individual off, master pause, profile absent, missing key, no provider credits, rate limits, private mode hiding responses, insufficient budget or evidence |
| Past results | The corresponding replay or study has generated its cache | No suitable archive or no completed computation |
| Real orders | Never a capability of this Practice app | The separate real-money system has its own operation and authorization |

No common “everything on” switch exists. A blank panel can mean **waiting**, **unavailable**, **off** or a genuine zero. Check the panel's timestamp, reason and count before interpreting a number. The refresh intervals below describe the browser. The recording and scoring processes have their own schedules.

## Current round · `/#today`

**Kalshi · Bitcoin 15m** shows the active round, time to close, index chart, price to beat, gap and Up/Down asking prices. **Pop out** opens the same signed-in tile at `/round`. Its visible view polls every second, maintains a local countdown and uses `since_ms` for updates. The chart breaks at missing samples and old quotes clear on rollover. A rolling 60-second average is different from the settlement window. The current ask is a quote. A trade in the public tape is another participant's transaction.

Read the main account's four questions in order.

1. **Is Bitcoin above the starting price?** Check the index, strike and locked seconds. The paper model uses one-second BRTI observations in the final half-open minute ending at market close. A momentary lead can reverse. Official terminal data resolves the contract.
2. **What is the app doing?** Waiting, entering, holding or exiting are strategy states. Read the reason. A missing or stale input, excessive spread, fees that cannot be confirmed, macro blackout or inadequate estimated edge can all prevent entry. A requested order can expire or fill in part.
3. **How much did we make or lose?** This is the main simulated account. Do not add its dollars to the 37 independent recipe balances, a Fair test or discovery wallets. A completed result can differ from the best available quote and from an interim mark.
4. **How is the 30-day test going?** This counts distinct UTC days with completed trades. Three losses among the first 100 completions can latch the safety stop. Review also requires the configured statistical evidence threshold, positive surplus, a sufficiently low upper loss bound, survival of one extra loss and at most 20% of episodes in a single day. The program can remain unqualified after 30 days. A qualification never turns on another app.

### Which main policy is running?

The [serve command](../../src/kalshi_btc_lab/cli.py) selects the explicit Phase D fair-value policy when the credential pair is configured, BRTI subscriptions are enabled and WebSocket support is available. A configured feed can still be disconnected. Without that selection, the [coordinator](../../src/kalshi_btc_lab/coordinator.py) uses its baseline path and evaluates applicable historical gates. Check `/api/status` for actual policy and reasons.

| Coordinator experiment | Purpose |
|---|---|
| `exp_001_fixed_single_entry_3pct_baseline` | Single-entry reference. A frozen benchmark when another policy runs. |
| `exp_002_multi_roundtrip_cooldown_candidate` | Registered cooldown candidate. Registration alone does not activate a policy. |
| `exp_003_subpenny_calm_theta_late_selective` | Historical late selective experiment with its walk-forward and safety status. Separate from the 37 accounts. |
| `exp_004_brti_fair_value_settlement_hold` | Forward paper check during the last minute. Separate from automatic portfolio discovery. |

The Phase D arm models 100 contracts, one entry, immediate-or-cancel execution and holding to settlement unless a sale is warranted. The policy lists 15–57 locked ticks, 2.5–46 seconds remaining subject to its latency floor, 55.0–98.5¢ asks, spread up to 0.6¢, maximum book age 1.5 seconds, a $5 projected gap, a $50 required flip move, 0.004 minimum modeled edge and 0.002 exit margin. It also checks data continuity, volatility shocks, confirmed series fees and blackout windows. Read the [model](../../src/kalshi_btc_lab/fair_value.py) and [historical protocol](../../research/kalshi_research/FAIR_VALUE_SETTLEMENT_PROTOCOL.md) alongside the running code. Frozen documents can describe earlier versions.

## Practice recipes · `/#recipes`

The combined table shows five original accounts, 25 comparisons and seven current timing trials. **What do you want to compare?** selects a cohort. A reference can appear in more than one filtered comparison. The combined list counts it once. The round tile also appears here.

- **Sort results** can select original order, 24 hours, seven days, a six-hour preview, lifetime profit, smallest drop, fees per finished trade, activity or name. Compare start dates, days traded and starting cash first. Recent dollars use completed quarter-hour windows. Lifetime columns keep their original time basis.
- A genuine no-trade zero in recent rankings needs sufficient observation coverage. Missing data is unknown. Read **waiting for fresh prices** separately from a functioning account that chose no purchase.
- Choose a recipe to see its timing, goal, stop or hold rules, available cash, at-risk and reserved funds, failed checks, cash skips and recent trades. Inspect attempted versus realized exits. A target sale can miss its target.
- Matching-purchase comparisons require the same round, order time, side, quantity and cost. That answers a different question from performance over all mutually known rounds. Inspect both. For the original forward groups use at least 30 distinct UTC entry dates with completed trades as a review checkpoint.

[All keys, families, fills and fees](recipes.md) explain how apparent duplicates arise.

## Fair tests · `/#lab`

**New test** creates one plan at a time. Enter a positive starting amount with at most two decimal places and one whole order size from 1 to 100. Choose 1, 7, 14 or 30 days and two distinct primary rule families. One day gives rankings only. Add 1–4 wallet slots, their allocations and sizes. A positive round cap is optional. Total allocated cash cannot exceed the wallet. **Split budget evenly** fills allocations. Unassigned cash stays idle.

**Start a practice test** schedules the next quarter-hour with at least ten seconds to prepare. Each of the 37 solo copies gets the full starting amount. The slots share one additional wallet. Starting does not reset the original accounts. A second simultaneous start is refused. Cancel a scheduled test or use **Finish after this round** and confirm the early end. A run already in its last round or settling cannot be shortened. An unknown result after 24 hours can leave an actual simulated debit locked. Wait for reconciliation before creating a new plan. Use **Saved tests** to reopen history. The last window of a saved run ends at its reported boundary.

| View | How to use it |
|---|---|
| All recipes | Sort by week, day, six-hour preview, whole-test profit, cooling versus prior day, drop, fees per dollar, trades, net without the three best wins or name. Filter by group and evidence, including cash skips and one representative per family. |
| Shared wallet | Inspect each slot's allocation, actual costs, available money, unused money, blocks and the same strategy's solo result. Earlier priority, cash and opposite-side restrictions matter. |
| Compare two | Select any two rows. Count buys by both, only one or neither. Inspect same-side concentration, opposite exposure, both losing together, worst combined result and the paired dollar gap. |
| Check a real trade | Select a clean matching slot and round. Enter no purchase or the side, contracts, average price in cents, fees and after-fee dollars. A local order time is optional and must be inside that round. Confirm a match, compare and clear the figures. The calculation stays in browser memory. Never paste credentials. |
| Recipe history | Open a name and inspect each reason for buying or skipping, signal, check, limit, arrival, fill, fee, sale and settlement. Distinguish waiting, known nontrade, incomplete and closed rows. |

The display can label rows comparable after 90% known rounds and 50 clean purchases for a week, or 10 clean purchases for a full day or shorter completed window of at least a day. Cooling compares two such days. Six hours always remains a preview. **Without best 3** removes the three largest positive trades if enough remain. **1¢ worse** subtracts one cent per filled contract. A full primary challenge has its own [stricter verdict requirements](research.md#run-the-manual-comparison).

## Research · `/#research`

**Daily briefing** shows recording quality for the last 96 closed markets, current stage, processing backlog, exclusions, discovered challenger, historical check, fresh evidence and cash and stress outcomes as they become available. Distinguish recent price coverage from the backlog's processed calendar. Expand the details for the fixed assumptions and completed studies. A provisional chart can move in either direction. The [research field guide](research.md) explains what each stage can establish.

**Why did each round fail?** lists recent failures in the first quality check. Look for the time the round opened, the first recorded price when known, and the longest pause for each reader. Expand the list to see earlier failures. A round can have several problems. [Read the evidence for a pause](quote-coverage.md) before comparing the results. Check the time range on each panel because the status and research reports refresh separately.

**Analysts** shows switches, costs, anonymous commentary, the statistics template, reliability and usefulness comparisons, an idea inbox and the status of prospective model evaluation. The statistics still work with every analyst off. [How to compare models](analysts.md#how-to-compare-models) explains blind scoring.

## Five-Minute Favorites · `/#favorites`

Twenty paper wallets back the leader at exactly 5:00 left and hold to the official result. Each combines a minimum gap ($150, $200, $250, $300) with a share of available cash (5, 10, 25, 50, 100 percent). Open **How does it work?** on the page for the full rules, the words and the limits.

1. **Start with the two cards.** Forward test covers new games only. History replay covers recorded games from before it began. Each card shows its best combination, how many quarter hours were judged and when it last reported. Never add the two together.
2. **Which combinations hold up?** lists a combination only when it is ahead in both experiments with at least 30 settled games in each.
3. **Choose an experiment** with the two buttons. The small table shows return by gap and share of cash. The large one has every figure. Select a heading to sort by it and again to reverse. On a phone use **Sort by**. A dash means nothing to measure yet and always sorts last.
4. **Select a combination** to see its balance line, its reasons for missed games and its newest 200 opportunities, with the limit, fill, fees and result.
5. **Which games are counted?** splits every quarter hour into judged, no reliable price, left out and no market record, with reasons. Compare coverage before comparing profit.

| Status | Meaning |
|---|---|
| Active | The wallet can take part in the next qualifying game. |
| Budget too small | Its share of cash could not buy one contract at the latest opportunity. A cheaper contract can still fit later. |
| Bankrupt | No cash is left and nothing is waiting for a result. A balance under $1 is not bankrupt. |

**Ask an AI analyst to evaluate it** copies or downloads the evidence without sending it. See [how to use the pack](analysts.md#evaluate-five-minute-favorites).

## Fee test · `/#maker-test`

Compare **Buy now** with **Wait up to 10 seconds** after the same signal. Start with net difference after fees and completed pairs. Check missed wins, avoided losses, partial purchases, excluded evidence and the shorter-wait comparisons. Each side settles independently. A positive delta favors waiting over the observed pairs. Thin or unknown queue evidence can prevent a conclusion. [The fee model](recipes.md#how-the-fee-test-differs) explains the assumptions.

## Past results · `/#history`

**What would have happened?** reads recorded-history computations. Compare recipe outcomes, entry price sensitivity and slower order assumptions. Check coverage, missing settlements and the period used to choose the rule. The chronological walk-forward study separates the 60/20/20 partitions. These cached views are separate from discovery's 144/48/future calendar. Reading the page never starts a new computation. Use a disposable copy for [replay commands](interfaces.md#command-line).

## More details · `/#details`

Expand **Prices, rules and connection details**. Check the active market, quote sources and age, WebSocket connection and BRTI. Read the 3% illustration as a calculation for 100 contracts. Keep evaluations, submitted orders, fills, contracts, completed episodes and markets in separate counts. Inspect main rules, saved-history coverage, public trades, recent official results and connection events. When comparing runs use UTC timestamps from the underlying records.

## Settings · `/#settings`

Here the signed-in owner can turn individual analysts on or off, pause or resume all, see setup, last result, next eligible run, month-to-date costs and projections, and return to their comments. A choice in Settings and the corresponding switch in Research write to the same record. Read it back after a connection failure. A first-time installation still needs an independent provider setup and budget. [Settings and the six exact models](analysts.md) cover the full lifecycle.
