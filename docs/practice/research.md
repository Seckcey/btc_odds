# Run an independent paper experiment

[Handbook](README.md) · [Run your own copy](launch.md) · [Try it offline](rehearsal.md) · [Recipe reference](recipes.md) · [Full statistical protocol](../../PAPER_RESEARCH.md)

A useful result for the real-money app owner is a **reproducible claim about a specific failure, uncertainty or improvement**. A report such as “slower orders changed 23 of 65 fills on shared clean rounds” can motivate an execution review. A leaderboard alone cannot establish which rule would make money. An independent instance owns its own evidence, clock, code revision, configuration and decisions. There is no automatic connection or promotion to Live.

## Choose the question before looking at outcomes

Pick one primary comparison. Write the short registration below in a private research log. Freeze its revision or digest and timestamp before the first evaluated opening. The app freezes its own run plan. Your reasoning, hypotheses, rejection rules and independent replication plan belong in the log. These recommendations supplement the built-in rules.

| Record | Example for a first prospective test |
|---|---|
| Question | With seven contracts per attempt, does buying only from minute 8 on improve net dollars versus buying from minute 3 on? |
| Mechanism | With less time left, a leader has fewer chances to lose its lead. But fewer games still offer a purchase, and the price may already say so. |
| Arms and unit | `settle` and `later_hold`. One closed market is one paired opportunity. Use all jointly known rounds, including known skips. |
| Primary measure | Sum of challenger net minus baseline net on shared clean rounds. Report each arm's net and idle cash as well. |
| Fixed plan | Independent $100 wallets, seven contracts, 14 full days. Separate two-slot illustration with $50 per slot, seven per buy, $7 shared cap. |
| Failure criteria | Predetermine tolerable drawdown and lost-opportunity limits. Reject a nonpositive advantage for this hypothesis. Flag sensitivity to missing data, timing, depth, fees and extreme wins. |
| Holdout | Name a future untouched period and a repeat on later nonoverlapping openings. Specify how often you will inspect results. |
| Provenance | UTC registration time, Git SHA, image ID, study version, policy digest, data origin, calibration period, prior searches, owner of the instance. |

For a first **offline** investigation, start with [the partial-fill rehearsal](rehearsal.md#3-run-a-first-experiment). Then change a single assumption in a separate disposable run and keep the original output. For example, use the same inputs but remove the temporary two-contract dip from a **copy of the synthetic tape** and compare arrival fills, cap blocks and cumulative net. Label all such results synthetic. A new calendar is required for any claim about future markets.

## Run the manual comparison

1. Check that the copy records: `python3 check.py` in its folder, then **Games** for the games that failed. Look up the entry rules in [Recipes](recipes.md). Register the new test before its first boundary. Collecting history begins immediately on a connected instance. Do not use a warm-up interval as confirmation.
2. Open **Compare → Fair test → Start a Fair test**. Under **Recipe to try** choose **Start later, then wait** (`later_hold`). Under **Compare it with** choose **Wait for the result** (`settle`). Enter `100.00` and `7`. The page offers 1, 7 or 30 days. For the 14 days in this example, [send the plan from a script](interfaces.md#fair-test-requests). **Original, then wait** is `hold`, which starts earlier, so check the keys in the saved plan. `hold` and `later_hold` also want room for a 3% gain, and `settle` doesn't. Name that second difference in your log.
3. Open **Shared setup** and add one to four slots. For the example select `settle`, then `later_hold`. Split the money evenly and set each size to seven. Set a $7 spending limit per game. This wallet tests competition. It does not determine the solo challenge. A funded second slot can be blocked by the first even if the first already sold.
4. Start the test once. Save the returned run ID, digest, UTC start, end, slot order and cap. Confirm the worker reports six current accounts for this example, the four solo copies and the two slots. A run with only one slot has five. Keep the collector, readers and lab running. Closing a tab is safe.
5. Read the answer at the top, **Your shared setup**, **How every recipe did in this test** and the game-by-game histories. The primary comparison uses all jointly known rounds. Record overlap, opposite directions, both lost, one-sided buys, neither bought, cash blocks, fees, worst round, drawdown, locked cash, missing and pending counts. Compare the full window with the previous day and week without repeatedly picking a new winner.
6. Wait for completion and settlement. A seven-day test schedules 672 rounds and needs at least 605 jointly known. Fourteen days schedules 1,344 and needs at least 1,210. Each arm needs at least 50 purchases on jointly known rounds. Neither an early stop, an interrupted version, nor a one-day test can receive a challenge verdict. The application labels the sign of the final dollar difference once eligible. It does **not** assign a p-value to this manual challenge.

[Plan validation](../../src/kalshi_btc_lab/lab_plan.py), [round accounting](../../src/kalshi_btc_lab/lab_results.py) and [the displayed decision](../../src/kalshi_btc_lab/static/lab_stats.js) are separate. Check all three before interpreting an unfamiliar saved run.

### A worked example

Suppose 1,280 of 1,344 scheduled rounds are jointly known. This gives 95.24% coverage. The challenger earns $2.20 from 60 completed purchases of seven contracts, the baseline earns $1.70 from 58, and every trade in this example belongs to the paired set. The difference is **+$0.50**. The manual label can legitimately read “Challenger ahead.”

Now subtract one extra cent per filled contract on the challenger. Its $2.20 becomes −$2.00 across 420 contracts. Remove its three largest gains of $0.94, $0.92 and $0.90 instead and the result is −$0.56. These are separate sensitivity checks. Apply comparable changes to the baseline before comparing stressed arms. Neither check alters the recorded verdict. The narrow lead depends on costs and a few wins. Report that fragility. A completed purchase is one trade even if it filled in pieces.

## Understand the automatic researcher

First [inspect quote coverage](quote-coverage.md). Compare like time slots, especially top-of-hour openings. Save the release time and report the number of scheduled, screened and replayed rounds before and after a feed change. A change in which rounds qualify can move a strategy's average result even when its instructions stay identical. Do not rank two strategies on different sets of rounds without disclosing that difference.

The networkless discovery service does **not** use a manual slot. It neither consumes approved analyst ideas nor learns a rule from the owner's ratings. Each step has a distinct purpose.

| Stage | Code and evidence | Permitted interpretation |
|---|---|---|
| Eligibility | [Source](../../src/kalshi_btc_lab/discovery/source.py) checks both readers, market timing, settlement and archived receipts. [Execution](../../src/kalshi_btc_lab/discovery/execution.py) reconstructs book order, timing and the broker. | Conditional on available, usable observations. The outcome is withheld from entry decisions. |
| Discovery | [Design](../../src/kalshi_btc_lab/discovery/design.py) and [selection](../../src/kalshi_btc_lab/discovery/selection.py) use 144 scheduled openings, the four recipes for calm prices and sizes 3, 7, 15. Fit through period 72 and 108, inspect the following 36 each time, then select after 144. | Exploration only. The slow copy with half the depth sits outside the search. The screening approximation is cheaper than full portfolio execution. |
| Selection | Rank by net minus drawdown, $0.05 per extra same-round attempt and $0.25 per extra entry with the same start and band. Break ties by plan digest. Exclude the benchmark as winner. Require three purchases. | A best negative score can still be investigated. Fewer than 24 usable training rounds or no eligible plan triggers a preset comparison with seven contracts of `later_hold`. Record this fallback. |
| Historical check | The next 48 scheduled openings evaluate the frozen choice. Initial discovery plus this check span 48 hours and allow an additional opening for sealing. | A past-data check. It cannot change the winner. A blank installation may have little usable history. |
| New evidence | [Queue](../../src/kalshi_btc_lab/discovery/queue.py) starts a fresh wallet on a future quarter-hour outside both windows. The first study schedules 14 days. Preserve the selection, seed, frozen calendar and round receipts. | Only the predeclared prospective window determines the automated verdict. Catch-up replays the same sealed calendar. It never fills in a missed market with a new one. |

For example, $12 net less $3.40 drawdown, eight extra attempts and two duplicate entries gives a screening score of $7.70. Do not report that score as profit. The final comparison uses a $100 portfolio against a separate $100 standard settlement benchmark with seven contracts and a $7 cap, plus idle cash. Alternative funding, deposit and withdrawal scenarios are descriptive. [The protocol](../../PAPER_RESEARCH.md#what-a-replay-means) defines exactly how cash is assigned.

### Read Five-Minute Favorites separately

[Five-Minute Favorites](../../PAPER_RESEARCH.md#five-minute-favorites) is a third experiment beside the manual test and the automatic study. It has no verdict and spends none of their statistical budget.

- **History is for ideas.** The rules came after the recordings, and many combinations were tried on the same games. Expect the best one to look better than it is.
- **Forward is the check.** Before looking, write down one combination, the measure and the number of settled games you will wait for. Count games, not wallets. Wallets with the same gap make the same picks, and a larger gap is a subset of a smaller one.
- **Compare coverage first.** Report judged, unpriced, excluded and missing quarter hours for both experiments. Lost games can be the fast ones.
- **Look at the shape of losses.** Compare the win rate with the average win, average loss and largest loss. At these prices one loss can erase many wins. A 100 percent share can fall to a budget too small to buy in a single loss.
- **Ask for outside opinions with the same evidence.** Use the [evidence pack](analysts.md#evaluate-five-minute-favorites) and record its digest.

### Read Cheap leaders separately

[Cheap leaders](../../PAPER_RESEARCH.md#cheap-leaders) is a fourth experiment. It has no verdict either.

- **The rules came from past games.** So nothing before the first full game after the install counts as a check, and the app shows no result for those games.
- **Write down one recipe,** the measure and the number of finished games you will wait for. Compare it with `yardstick` over the same weeks. That shows whether its extra conditions help.
- **Seventeen accounts are not seventeen tests.** They share one estimate and the same games. Count games, and expect the best of the seventeen to look better than it is.
- **Read the skipped minutes.** `coverage` in `value/report/results.json` counts every minute without usable prices, with its reason. Those can be the fast ones.

## Decide whether the automatic study found anything

Read the [verdict code](../../src/kalshi_btc_lab/discovery/evidence.py) before translating “ahead” to the owner. Count consecutive 96-opening blocks starting at the study boundary. Compare the challenger's net with the benchmark's net and separately with zero in each block. Remove ties separately in each comparison.

- Finish the scheduled period with at least 90% usable rounds, some usable evidence in every block, at least 50 buys in each active arm and stress results for every primary pair.
- Study number `n` allocates `0.05 / (n × (n + 1))` across the two comparisons. Each receives half. Each sign test needs at least `max(10, ceil(log2(2 / alpha)))` untied days. The forward calendar grows beyond 14 days starting at study 20 so a perfect sequence could still pass.
- Count days with positive differences. For `w` positive out of `d` untied days, sum `choose(d, k) / 2^d` from `k = w` through `d`. In study 1, the cutoff is 0.0125 per comparison. With 12 untied days, 11 wins give 13/4096 ≈ 0.00317 and 10 wins give 79/4096 ≈ 0.01929. Only the first clears that cutoff. Both comparisons must pass.
- Require positive total net above the benchmark and a positive stressed net as well. A pass is **Paper signal only · repeat independently**. Daily signs ignore dollar magnitude. Correlated days and missing markets can bias an interpretation. The built-in allocation covers only this protocol. It cannot cover arbitrary hand-picked searches or multiple independent installations.

| Observation | What to record next |
|---|---|
| **Interrupted by an update** | The study before this one ended because the copy got other rules. It has no result. Start your count at the new study. |
| Worker unavailable, wrong version, stale report, damaged archive or reader outage | Operational failure. Locate the first lost opening and preserve both good and bad records. Restore the matching version. Do not count it as a market loss. |
| Catch-up, still collecting or unsettled | Provisional. Record backlog, closings processed and the planned end. |
| Missing samples, too few buys or untied days, no complete stress comparison | Insufficient evidence. Preserve the attempted study. A new study gets a new preregistration. |
| Enough evidence and the fixed conditions fail | Rejection. Record the specific failure even if one chart looks favorable. |
| All automated conditions pass | Request an independent future repeat. Report what would falsify the result and what the simulator cannot observe. |

## Keep the evidence usable

1. **Separate the clocks.** Record market open and close, source time, collector receipt, strategy decision, modeled arrival and confirmed settlement. The countdown and a convenient daily date can hide a delayed receipt or a different UTC boundary. Use the clock the particular study defines.
2. **Trace one round end to end.** Match the ticker and opening in both reader records, archive digest, decision, order, fill quantity and price, fee, result and per-round net. Track a known skip and an excluded gap as well. When a position has an unknown outcome, inspect locked cash. Never manufacture a refund.
3. **Count each opportunity once.** Many updates, multiple fills, overlapping wallets and repeated replays can represent the same market. Different agents observing the same opening provide a replication of the pipeline, with correlated economic evidence. Deduplicate by study, arm and opening. Report distinct market and day counts.
4. **Test an explanation.** Compare timing controls with the matching starting cohort. Compare the two sides of **Buy now or wait** only where both have the same complete evidence. A new fill model, latency assumption or cost scenario is a sensitivity study. A changed strategy needs a fresh prospective window.
5. **Protect the holdout.** Keep discovery, historical check and prospective windows disjoint. Never refit an entry threshold after seeing a holdout and then call that window new evidence. Record even failed and negative runs. Log every additional comparison and its policy for false discoveries.
6. **Retain reproducibility.** Use the [backup steps](operations.md#backup-and-restore). Keep immutable raw and manifest digests, private reports and revision identifiers together. Verify the digest before replay. The public repository should receive only reviewed methodology, code and synthetic examples. Keep private raw evidence and credentials out of Git and model prompts.

## Hand the owner a decision packet

The purpose is to identify what deserves closer review in the money app. A robust observation can motivate a proposal to improve fill logging, timing diagnostics or a simulator assumption. A manual result cannot switch a rule on, fund an account or submit orders. Do not copy files or settings between apps. Check any claimed mismatch against independently authorized evidence in a separate review. The **Check a real trade** calculator is local to the browser and cannot validate unseen executions.

Copy this into a private report. Keep unknowns explicit and attach only evidence the recipient may inspect.

```text
Paper study title, researcher, UTC registration, decision date
Question and one change under test
Prior searches, protocol version and fixed rejection criteria
Git SHA, image ID, run/study ID, rules digest, archive digests
Synthetic / historical / prospective, dates, timezone, collection gaps
Initial budgets, sizes, slots in order, cap, fills, fee and stress assumptions
Benchmark, idle cash and challenger, including exact rule keys
Scheduled / observed / excluded / pending / known skips with reasons
Distinct markets and days, buys, partials, misses and affected contracts
Per-arm cost, fees, net, worst round, drawdown and locked cash
Paired difference, overlap, contrary positions, exposure to shared pauses
Sensitivity to timing, depth, missing rounds, one cent and top three wins
Automated study only — both sign counts, cutoffs, p-values, stress completeness
Manual label and automated verdict reported separately
Independent repeat and unresolved limitations
Decision — reject, insufficient, operational repair or repeat on new evidence
Proposed improvement to investigate, owner, falsification test, rollback idea
Private evidence location and reproduction instructions
```

For an AI-suggested idea, add its normalized recipe ID, blind decision date, the exact follow-up run and whether other analysts proposed the same thing. A useful explanation score measures communication. Evidence about trading behavior requires its own matched experiment. See [analyst evaluation](analysts.md#how-to-compare-models).
