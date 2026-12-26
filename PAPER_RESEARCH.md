# Automatic paper research

For a new research instance, start with the [Practice handbook](docs/practice/README.md). It includes [an install guide](docs/practice/launch.md), [worked experiments](docs/practice/agent-study.md), [dashboard reference](docs/practice/dashboard.md), [analyst settings](docs/practice/analysts.md) and [evidence handoff](docs/practice/research.md). This document specifies the automatic study and its optional commentary service.

Research runs independently of **Fair tests**. The existing tests, orders and scores are untouched. The worker reads only practice inputs, has no network or credentials and cannot promote a result. The dashboard reads the briefing at `GET /api/practice/research` and the [closed-round explanations](docs/practice/quote-coverage.md) at `GET /api/practice/research/rounds`. They share the existing Practice sign-in and serve separate, atomically published summaries. Both are read-only and uncached. Keep the data and reports private.

## Reading the briefing

- **Practice quality** checks both readers over the latest 96 closed markets. Both need complete coverage, positive samples, zero gaps and pauses strictly under five seconds. A missing market or row is unknown. A shared pause can start before the first recorded frame. This is a diagnostic clue, not a causal verdict. Sample delays are counted separately. The 24-hour study figures use processed round closes and can lag during catch-up.
- **Discovery** uses 144 consecutive 15-minute periods. Each passing round is replayed for three, seven and fifteen contracts of every recipe. The catalogue is the one of the Fair test, the [four recipes for calm prices](docs/practice/recipes.md#when-prices-are-calm).
- **Selection** scores every recipe alone and a reproducible random sample of mixes of two to four recipes, each in both orders, with 80% or full allocation and $7, $15 or $24 caps. Solo attempts are screened in time order with slot priority on ties, cash, same-side, busy and cap checks. This approximation cannot reproduce every retry, sale or competition for depth. The score subtracts drawdown, five cents per overlapping attempt and 25 cents per similar entry beyond the first from net dollars. A zero score represents idle cash. Three buys are required. The benchmark is excluded as a winner. Even a negative best score is labeled and tested. With fewer than 24 usable rounds or no eligible candidate, a preset comparison with seven contracts of `later_hold` runs instead.
- **Walk-forward** fits at 72 and 108 periods and estimates performance on the next 36 each time. The final selection uses all 144. All scores, assumptions, order and recipe versions are retained. These estimates support discovery only.
- **Historical check** uses the next 48 periods with the challenger already fixed. The first installation seeds both windows from two days of closed history, allowing an additional period for sealing. Results cannot change the choice. **New evidence** uses a fresh wallet and starts on a future quarter-hour after selection and outside both windows. The calendar (initially 14 days) is fixed even when the worker falls behind. Later studies use new nonoverlapping windows. No missed round is retroactively traded. A restart can finish processing the same sealed evidence.
- **Verdict** uses only the $100 challenger against $100 holding up to seven settlement contracts per round (recipe `settle`, $7 cap) and no trade. Inspecting an interim report cannot trigger a decision or alter the schedule. At least 90% of scheduled rounds (initially 1,344), coverage in every day block, 50 confirmed buys per active arm and 10 untied days per comparison are necessary. Each one-sided exact sign test counts profitable 24-hour differences, excluding ties. Study n gets 0.05 / (n × (n + 1)), split equally across both comparisons. This spends at most 0.05 across repeated studies. A study with too few untied days to reach its adjusted cutoff even with all wins reports insufficient evidence. Starting with study 20 the predeclared window grows to the minimum whole days that allow an all-wins sequence to reach the cutoff, without changing the threshold. The schedule is chosen before training. Related market days can violate the independent-sign assumption. The test concerns daily direction, not expected profit. A positive signal additionally requires positive net dollars above the benchmark and positive stressed net. Even that needs independent repetition. Time-of-day slices, daily variability, alternate funding and stress are descriptive.
- **Interpretation** is conditional on acceptable data. Missing rounds could be systematically different. Exclusions are not losses or zeros. Drawdown is the peak-to-trough change in settled net and ignores external flows. Losing streaks count consecutive negative rounds and break on gaps. New evidence may be insufficient for a long time.

## What a replay means

The practice readers must agree on quality before expensive work. The worker reads the collector's sealed gzip book in receipt order. It reuses the practice quote, account and immediate-or-cancel broker code in disposable storage. It never gives the strategy the outcome. Late, invalid and crossed quotes cannot trigger an entry. The fee multiplier is carried between confirmations, with a maximum age under five seconds at accepted observations. Missing collector timing, an evaluation lag over 1.5 seconds, an unusable start, internal or ending gap of five seconds, or a missing or late result excludes the paired round. Unconfirmed execution is handled per comparison as described below. Confirmed settlement must fall between close and 90 seconds later, before any next eligible entry. The receipt clock approximates delivery. It cannot reconstruct exact client or worker latency.

Only observation-matched trials count. A shared recording error, an unknown primary pair or an incomplete discovery panel excludes the round. During validation, an uncertain auxiliary wallet is excluded only from its own series. It resumes from its last confirmed state. Any missing stress result on a primary pair precludes a positive verdict. No wallet changes are committed from an excluded simulation. The study therefore describes a conditional sequence of clean opportunities, not what an uninterrupted account would have earned. A known nontrade on a usable round contributes zero. Immutable records include the input archive digest for accepted replays. Preserve original archives for reproducibility.

A 1.25-second price check precedes a 250 ms order. At arrival, the broker uses continuous recorded depth, limits, rounding, fees, partial fills and cancellations. The stress copy uses 1.5 seconds and half depth. A desk serializes orders and blocks opposite exposure after a buy. Remaining visible liquidity may be shared with other traders or disappear. Simulated results cannot establish real fill quality.

Slots keep separate cash within a wallet. Fees are already in net. Available slot cash excludes pending reservations. Purchase costs count toward the round cap even after a sale. A slot skips unaffordable attempts. At a committed boundary no order is pending, so equity equals slot cash plus idle cash. Cumulative costs and peak reservations are historical measures, never extra deductions.

Separate starts of $50, $100, $150, $250, $500, $600 and $1,000 share the frozen risk settings. An eighth $100 scenario adds $500 to idle cash at midnight Pacific on January 1, 2027 only if that date falls in its window. A shortage scenario attempts a $75 withdrawal after four days and restores the same funding after eight. Flows apply once at the next usable opening. No borrowing or assumed future funds. No scenario reads a private balance.

## Running and recovering

Both practice Compose files define `discovery`. Precreate a private `discovery/report` under the practice data root owned by UID 1000. Use the matching practice image for the worker and dashboard. Only the dashboard needs the new read-only report mount. The `discovery` service needs no database migration, key, port, external inference or cloud account. Never use the other application's checkout, ledger or services. Run only explicitly targeted services with the practice release lock, verified prior images and manifest and a flat practice window. Preserve the original readers, manual test worker, collector data and existing report trees.

- Limits are 0.5 CPU, 768 MiB RAM, 64 MiB temporary space and 48 processes. The worker lowers scheduling priority, yields at one-minute host load 3.5, waits for reader heartbeats within 30 seconds and pauses before 1.8 GB of SQLite data or under 2 GiB free. A replay that exceeds ten minutes is excluded so one oversized book cannot stall the queue. A load or operator pause retries the unfinished job. There is no automatic deletion. CPU seconds and peak resident memory are per process, database size excludes transient journal and log space. Health checks measure publication freshness, including waiting or paused reports.
- Create `discovery/PAUSE` to yield, remove that file to resume. A running job may finish or restart from its beginning. Stop the discovery service for a consistent offline backup of its private directory. The single writer takes `worker.lock`. The queue and evidence live in `research.db`. A unique opening and a transactional insert prevent duplicate scoring. Plans and trial rankings freeze in one transaction. A changed protocol closes an unfinished study with the verdict **Interrupted by an update**, which is no result, and the next study starts after the last opening that the old one saw. An image from before this rule stops instead, with the message `Protocol changed during a trial`, until it gets its own study back. The [way back](docs/practice/update.md#5-go-back) does that. Never relabel or overwrite an old study.
- Check the status, last update, processed count, backlog and exclusion reasons. A stale summary is not proof of a working researcher. Persistent retries need inspection of reader health, permissions, storage and the exact study version. For a reporting rollback, restore the previous discovery image and manifest under the release lock. Recreate only discovery and retain all research data. If the shared collector also needs to change, follow the [separate restart checks](deploy/proxmox-vm/README.md). Do not restart the host or remove volumes.
- The optional [analysts](#optional-analysts) use a separate service. Nothing above depends on it.
- Run `python -m pytest tests/test_discovery.py tests/test_feed_quality.py tests/test_feed_rotation.py tests/test_quiet_feed.py tests/test_collector_archive.py` and the [full Practice suite](docs/practice/maintenance.md#full-practice-suite) with locked dependencies in a synthetic Python 3.12 environment. The browser fixture runs `tests/lab_preview.py` with `tests/research_browser.cjs` on isolated loopback. No real data belongs in tests or code reviews.

## Five-Minute Favorites

This is a separate, fixed experiment with its own `favorites` service, folder and wallets. It shares no plan, wallet, verdict or statistical budget with the automatic study above. A result here never becomes a challenger.

- **Question.** Does it pay to back the side that BRTI favors exactly 300 seconds before the close and hold to the official result? Twelve wallets cover three minimum gaps and up to five shares of available cash.
- **As of the cutoff.** The signal uses the newest BRTI tick whose source time and receipt time are both at or before the cutoff and at most three seconds old. The price to beat and the order book must also have been received by then. A frame received at the cutoff counts. A later one can only fill the order, which arrives 250 ms after the cutoff.
- **A quiet book is not a dead feed.** An unchanged book stays valid. It is used only if the next update follows on the same connection with the next sequence number, delivered within 1.5 seconds and received within five seconds of the cutoff. That update proves continuity and its prices are ignored. A disconnected, cut-off or delayed recording is a counted miss, never a fill.
- **Two samples.** History replays every recorded market that opened before the frozen boundary, in order. It was recorded before the rules were chosen, so it is exploratory. Forward judges each game live from the first full quarter hour after the first start. A missed cutoff is recorded as a miss and never filled in later.
- **Coverage.** Each game is evaluated, unpriced or excluded with a counted reason. Quarter hours without a market record count as missing. History needs raw BRTI, a price to beat recorded in time and an official settlement time. A qualifying game also needs a complete WebSocket book. Older imported packages have none of these recordings and are excluded at once. A result without a usable settlement time is counted apart from a missing result. The close never stands in for that time, because it would release winnings too early. Nothing is estimated to fill a gap.
- **Reading it.** All 12 wallets see the same games, so they are not independent. There is no significance test and no automatic verdict. Thirty settled games is a display threshold, not proof. Write down which combination you expect to win before the forward sample grows, and judge it only on forward games after that.
- **Changing a rule.** The worker refuses to open wallets that belong to other rules. The shared broker, fees, order book and practice reader count as rules here. The one exception is a change that leaves every decision, fill and payout of the remaining recipes the same, such as taking recipes out. Then [its rules](src/kalshi_btc_lab/favorites/rules.py) name the older code in `EARLIER`, and the wallets go on. Otherwise keep the old folder and start a new one.

The [design, ledger and limits](src/kalshi_btc_lab/favorites/README.md) are documented beside the code. The scheduled analysts below do not receive this experiment. The owner can [hand over a separate evidence pack](docs/practice/analysts.md#evaluate-five-minute-favorites).

## Cheap leaders

This is another separate, fixed experiment with its own `value` service, folder and wallets. It shares no plan, wallet, verdict or statistical budget with the automatic study, and a result here never becomes a challenger.

- **Question.** Does it pay to buy the leading side when it costs less than Bitcoin's own moves say it is worth, and to hold it to the official result? Seventeen wallets of $2,000 trust the same estimate and ask for [different reasons and checks](docs/practice/recipes.md#cheap-leaders). One of them, `yardstick`, asks for none and is the comparison for the others.
- **The estimate.** It forecasts how far Bitcoin can still move, from the moves of the last 5, 15, 60 and 240 minutes and the usual pace of this half hour of the week. Fat tails are allowed for. Its numbers were learned once from the Bitcoin prices of April to July 2026. No Kalshi price was used, and nothing is learned while the wallets run.
- **The recipes.** Their limits were chosen on past games. So those games can't confirm them, and the app shows no result for them. The accounts start with the first full game after the first start.
- **As of the end of each minute.** The program knows the newest index price that had arrived by then and the order book that a next update proves to be complete. A price to beat that came later does not count. It decides within five seconds or not at all. The order arrives 250 ms after the end of the minute, takes what is offered up to 1¢ above the price that it saw and cancels the rest.
- **Saved first.** Every decision goes into the wallet file before Apex Live can see it, and nothing can change it afterwards. If the program stops before the orders of a decision are through, they count as missed.
- **Coverage.** Every minute from 1 to 13 is judged or skipped with a counted reason. A game that the program never saw counts as missing. Nothing is estimated to fill a gap, and a reason that can't be tested counts as absent.
- **Reading it.** One side per game, so all purchases of a game count as one trade. All 17 wallets win and lose together. There is no significance test and no automatic verdict. Thirty finished games is a display threshold, not proof. Write down one recipe and compare it with `yardstick` over the same later games.
- **Changing a rule.** The worker refuses to open wallets that belong to other rules, as with the favorites. [The list](src/kalshi_btc_lab/value/rules.py) holds everything that can change a decision, a fill or a payout.

## Optional analysts

The signed-in owner can select each analyst in **Settings** (`/settings`). **Pause all calls** preserves the individual selections. A new, unconfigured installation has no individual analysts selected. Returning installations preserve the control log. The owner views require sign-in. The statistical worker runs independently and never consumes analyst output.

### What leaves the machine

The only market evidence used by the `analysts` service comes from `brief.json`. The container also mounts the [Five-Minute Favorites](#five-minute-favorites) report folder read-only for a manual evidence pack. The worker never opens it, and no request contains it. The service also reads its own setup, ledger and the owner controls. Around 7:05 AM Pacific it freezes one fact sheet. Every request contains the following.

- The fact sheet. It holds counts, rounded paper results with the previous sheet's values, the study number, the study stage, the first 12 characters of the protocol hash, codes for this verdict and the last finished one, and three times. Those are when the figures were computed, how far the reader checks reach and when the previous sheet was computed.
- Fixed instructions and an answer format. They describe the lab, its test rules and the allowed codes.
- On weekly idea runs, the instructions also list every recipe in the discovery catalogue with its short name, price band, start minute and exit settings.

Balances, market tickers, the chosen challenger, exclusion reasons, rationale, your scores and your username are never sent. The worker does not receive your username at all. Approve data sharing with a provider on this basis.

An unknown verdict, an unexpected format or counts that cannot be right stop the run. Figures or reader checks from more than 30 minutes ago are never used, and no request leaves after its sheet passes that age. The morning is skipped if no acceptable summary appears within 30 minutes of the planned time, and there is no catch-up. While `settings.json` is missing or damaged the worker schedules nothing and shows no next run. Once it is readable again, your configured time applies. A morning still ahead or inside its 30 minutes runs, and missed ones are listed as skipped without a request. When the first valid settings arrive after the planned time, the first run is the next day. The one exception is the [early first run](#the-early-first-run), which the key wizard turns on.

Every enabled model gets the same instructions, sheet, answer format, deadline and output allowance. It returns codes and references only. A wrong window, arm, comparator, direction or verdict rejects the whole answer. So does a claim whose cited facts do not show the problem that day, a next step that does not fit, or an idea whose mechanism does not match its recipe. The page then writes the explanation from the frozen sheet. That wording is saved once and is not rewritten by later versions. Provider text is never shown, logged or stored. A template built from fixed rules always appears and is never credited to a model.

### Upgrading the Opus analyst

The current [Anthropic model ID](https://platform.claude.com/docs/en/about-claude/models/overview) is `claude-opus-5-6`. The worker sends that exact ID. A reply from Opus 5.5 is rejected. No additional analyst or request is scheduled for the upgrade.

- A fresh installation uses the new ID. For an existing installation, the worker can read the old `claude-opus-5-5` settings block. It keeps its approval, verified rates, reasoning and spending limit. A valid list of releases accepted for 5.5 applies only to that version. If you maintain the settings by hand, replace the old block with the new one and review any `accepted_versions` for 5.6. Do not list both IDs. A duplicate blocks Opus and leaves the other analysts available.
- The latest saved Opus choice and the shared pause still apply. Charges and unresolved reservations for both versions use one monthly Opus allowance and count once toward the shared limit. The new model starts with an empty performance record. Old reports, draft authors and ratings keep their original identities.
- A queued 5.5 request or retry ends on upgrade. A request interrupted after sending keeps its reservation when the cost is unknown. The worker never resends it. A restart does not create an extra morning or replace an existing report.
- Update the dashboard and worker together using the [server upgrade notes](deploy/proxmox-vm/README.md#optional-analysts). Check the next scheduled result to confirm API access. A successful developer CLI run uses a separate account path.

### Setting it up with the key wizard

On the production server the owner enters keys in a terminal wizard. The [server guide](deploy/proxmox-vm/README.md#optional-analysts) lists the operator steps around it. Start it from a normal terminal window on a computer that already knows the server's host key.

```bash
ssh -t -o StrictHostKeyChecking=yes <user>@btc-bets python3 -I -B /srv/kalshi-btc-lab/app/deploy/proxmox-vm/analyst_setup.py
```

- It asks for one dedicated API key each from [OpenAI](https://platform.openai.com/api-keys) (Astra and Sol), [Anthropic](https://platform.claude.com/settings/keys) (Opus and Fable) and [Google Gemini](https://aistudio.google.com/apikey) (Neon and Carbon). A chat subscription is not needed. Google keys may start with `AIza` or `AQ`.
- Typing stays hidden. Enter skips a key or keeps the saved one. Ctrl-C before the final `yes` cancels everything. The wizard refuses to run without a real terminal, and it never takes a key from the command line.
- It checks only the format of a key and contacts no provider. Access is verified by the first actual reply. Until then **Settings** shows a new analyst as Unverified. A wrong or unfunded key shows up there as a failed call. If that happens in the first run, a corrected key is first used the next morning, because the run does not repeat that day.
- Replacing a key does not check the new one either. The status on the page keeps describing earlier replies until the next actual reply, so Connected can still refer to the old key.
- Cancelling before the final `yes` changes no file. Neither does entering no new key once setup is complete. If an interrupted first setup saved a key but not the settings, the next visit offers to finish with the saved keys. Confirming then writes `settings.json` even when you enter no new key. A power loss during a save can leave a private draft file in the setup folder. The next save you confirm removes it and leaves every other file alone.
- Keys are saved on the server in the analyst setup folder. Saving one allows paid API calls for its analysts that are switched on. They receive the limited paper fact sheet and instructions described above. They have no way to trade.
- One provider is enough to begin. Run the wizard again to add or replace a key. Once `settings.json` exists, later visits never change settings, rates, limits or switches, and they never repeat a run.

The first visit also writes `settings.json`, after the keys, so the worker never starts on half of them. It contains these choices.

| Setting | Value |
| --- | --- |
| Monthly app budget | $15.00 shared by all six. The ceiling per analyst is the same $15.00 and adds nothing |
| Schedule | 7:05 AM Pacific daily, with ideas on Mondays |
| Results | Visible from the first run |
| Requests | Up to 6,000 output tokens with `low` reasoning |

| Model | Input | Output | Cached input |
| --- | ---: | ---: | ---: |
| `gpt-6.3-astra` | $8 | $40 | $0.40 |
| `gpt-6.2-sol` | $2 | $10 | $0.10 |
| `claude-opus-5-6` | $4 | $20 | $0.20 |
| `claude-fable-5-2` | $8 | $40 | $0.20 |
| `gemini-4-neon` | $3 | $15 | $0.15 |
| `gemini-4-carbon` | $4 | $20 | $0.20 |

These are standard US dollar rates per million tokens, dated December 21, 2026. Compare them with the pricing pages from [OpenAI](https://developers.openai.com/api/docs/pricing), [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing) and [Google](https://aistudio.google.com/docs/pricing). Update `settings.json` by hand when a rate changes.

Some providers charge extra to store a prompt for reuse. Each fact sheet is used once a day, so that would only add cost. The requests avoid it as follows.

- OpenAI can store prompts automatically at 1.25 times the input rate on these models. Every request sets `prompt_cache_options` to `explicit` mode and marks nothing to store, which avoids cache writes. See the [OpenAI caching guide](https://developers.openai.com/api/docs/guides/prompt-caching).
- Google has announced cache write pricing for Gemini 4 from January 12, 2027. Every request already sets `cacheControl` to `OFF`. See the [Google opt-out](https://aistudio.google.com/docs/caching?generate-content=true#opt-out-cache-writes). The app has no cache write rate and does not count such writes for Google, so compare the Google usage page after that date.
- Anthropic requests ask for no caching.

If OpenAI or Anthropic still reports a cache write, that request keeps its full reserve and shows as unconfirmed.

The budget is the app's own estimate and does not guarantee a provider's invoice. Set a spending cap with each provider too. With all six on, the page's illustrative 30 days come to about $14.97. Late in a month some analysts can therefore be skipped with a budget reason.

#### The early first run

The wizard's settings include `"first_on_connection": true`. The setting is off unless it is present, and it matters only while the ledger has no run at all. The first run then starts about a minute after an enabled analyst has a saved key in the right format, once the practice summary is current. That minute restarts whenever a switch changes or an analyst gains or loses its key, so six switches turned on in a row join the same run. On a Monday it includes ideas.

- It uses the real current time and the same frozen batch, budget, expiry, retry and answer checks as any morning.
- It needs a summary that stays valid for at least five more minutes. That leaves time for a slow daily answer and the weekly request behind it. With less time left, it records nothing and waits for the next summary.
- If the practice readers are still finishing the latest round, it waits for them for up to ten minutes, counted from the first usable summary. It starts as soon as they finish and the minute above is over. After ten minutes it uses the current summary as it is. Newer unfinished summaries do not extend the wait. It starts over when a switch changes, an analyst gains or loses its key, the settings or switches cannot be read, or no usable summary is left.
- It takes that day's place. A restart, a new key, another switch or 7:05 AM cannot start a second run that day, even if the first one failed. The next run shows as the following morning.
- An analyst that is switched on or gets its key later joins the next morning.
- While it waits, no morning is recorded or made up later. The worker reports a reason instead of a next run time.

Keep the ledger. A new empty one would allow an early first run again. Images older than this setting refuse the settings file and send nothing.

### Setting it up by hand

Other installations keep every default below and start with the next scheduled morning.

1. Create `analysts/control` and `analysts/worker/report` under the practice data root, owned by UID 1000. Do this before updating the dashboard. Without them a switch change reports that it was not saved.
2. Create a setup folder outside the source tree, owned by UID 1000 with mode 700. The public manifest uses `/srv/kalshi-btc-lab/analyst-setup`. The local manifest uses `KALSHI_ANALYST_SETUP`. Only the analyst service mounts it.
3. Add `openai.key`, `anthropic.key` or `google.key` as needed with mode 600. Use dedicated API credentials with a provider-side spending cap. A chat subscription is not an API credential. A key readable by other users is refused.
4. Add `settings.json` with mode 600. Confirm the model ID, access, data terms and current rates with each provider first. The app never guesses a price.

```json
{
  "version": 1,
  "shadow": true,
  "weekly_ideas": false,
  "hour_pacific": 7,
  "minute": 5,
  "max_output_tokens": 6000,
  "monthly_limit_usd": "REPLACE",
  "models": {
    "gpt-6.3-astra": {
      "approved": true,
      "verified_on": "YYYY-MM-DD",
      "input_usd_per_million": "REPLACE",
      "output_usd_per_million": "REPLACE",
      "monthly_limit_usd": "REPLACE"
    }
  }
}
```

Amounts are quoted decimals. Optional model settings are `cached_input_usd_per_million`, `reasoning` (`low`, `medium` or `high`) and `accepted_versions`. Without a cached rate, cached input is priced at the full input rate. An accepted version must be the exact model ID followed by a release tag such as `-001` or `-preview`. Dated versions are accepted without listing them. A different model name is a settings mistake and blocks that connection. The other five IDs are `gpt-6.2-sol`, `claude-opus-5-6`, `gemini-4-neon`, `gemini-4-carbon` and `claude-fable-5-2`. The endpoints are fixed in the code. A reply from any other model is rejected.

5. Start only this service. On a private copy, load `shell.sh` and run `pc --profile analysts up -d --no-build --no-deps --wait analysts`. On a server, use `kalshi-lab start analysts`. Settings and keys are read again on every pass, so rotation needs no restart. To remove the feature, stop `analysts`. The switches and history remain.

### Switches, retries and cost

- Turning an analyst on needs the latest page state. It joins the next eligible batch. The optional first-on-connection run can happen earlier than the normal morning schedule. Turning one off always saves, even from an old page. Any off and on cycle invalidates earlier work. The worker checks the switch again as the last step before sending, before a retry and before accepting an answer.
- Each batch freezes the exact request. Withdrawing approval or changing the private check, weekly ideas, reasoning, output allowance or prompt cancels its unfinished work, including after an update. Charges already made are kept.
- The last check runs immediately before each call. It reads the settings, the credential and then the switches again. If the credential, rates, rate verification date, either limit or accepted versions differ from those used for the reserve, nothing is sent, the reserve is freed and that request is cancelled for the day. Later requests use the new values, including a rotated key. A change after this check cannot recall the request. Its answer can still be used after a valid rate, limit or key change, and its charge uses the reserved rates.
- The provider calls used here cannot be cancelled once sent. A late answer is discarded and its charge is kept. If the switches or settings cannot be read when a reply arrives, the reply is held until they can be read or the deadline passes. A reply that cannot be saved, for example because a backup has the ledger open, is also held and saved on a later pass. It is not requested or charged again, and other analysts continue.
- Only a failed connection, a 429 reply or Anthropic's 529 reply is retried, once. A timeout, a broken connection, a 503 or another server error is ambiguous and is not resent. The same applies to a worker restart during a call.
- Before each request the worker reserves the highest charge your saved rates allow and checks both monthly limits. A request without complete usage figures keeps its full reserve and shows as unconfirmed. Totals then read "At least". Compare them with the provider's usage page. These limits are estimates based on your configured rates, so keep the provider-side cap as well.
- When the combined limit runs low, waiting calls first give earlier replies a chance to free their reserves. After that, analysts that no longer fit are skipped with a budget reason. The order rotates with each date so the same analysts are not always first.
- The 30-day estimate assumes 37.5 daily calls of 6,000 input and 900 output tokens. With weekly ideas it adds five calls of 12,000 and 2,500. Real answers under the current settings replace these figures after five daily or three weekly answers. Refused and unconfirmed calls are never averaged in. Each attempt in the ledger keeps its rates, their verification date, reasoning setting and output allowance.
- `worker/state/analysts.db` holds sheets, jobs, attempts and drafts. `control/control.db` holds switches, reviews and scores as an append-only log. If the dashboard stops in the middle of a save, the worker sends nothing until you open **Settings**. That read can roll back the interrupted save and return to the last saved state. A log missing a required table or column is reported as unreadable, and it blocks reads, saves and new requests. A corrupt page deeper in the feedback history is different. A switch change may still save even though the overview cannot load. When the worker cannot read the full feedback history, it sends no new requests on that pass. A zero-byte file reads as new, with all analysts off. The app does not repair corrupted tables or restore a backup for you. Stop the affected services, which are the dashboard and `analysts` for `control.db`, before restoring a good backup. Also stop the relevant service before copying either file. The report folder holds generated copies of the last 90 mornings and up to 100 recipes. The ledger keeps everything.

### Private check, comparison and ideas

`shadow` defaults to true. Calls run and cost money, but answers stay hidden. The comparison tables still show accuracy totals, reliability and cost. Review at least 14 private days before setting it to false. The page counts the days but does not enforce the wait.

Published answers appear together after the last analyst finishes. With two or more, names stay hidden until each answer has a score from 1 to 5 or you choose to show them. Scores enter the comparison only after that. Accuracy for a morning you have not finished scoring joins after a week, because an earlier change in the totals could name an author. Reliability and cost always count at once.

Comparisons use only mornings both analysts answered and need at least 10. Availability uses every eligible morning. A new confirmed version, prompt, reasoning setting or output allowance starts a new history. A failed or mismatched reply does not. Treat 30 days as a checkpoint. There is no blended score.

`weekly_ideas` works only after the private check. Each Monday an enabled model can offer up to three recipes from the existing discovery catalogue. Drafts are frozen on arrival, equal recipes are grouped and every proposer keeps credit. Names stay hidden until your first decision, and per-analyst counts leave out a draft until then. If only one analyst was on, you will still know who wrote it. Approval is a recommendation for a separately reviewed catalogue release. Nothing is added to discovery automatically.

**Paper results** stays pending. Comparing analysts on future rounds needs a new predeclared protocol with equal slots, matched windows, a frozen baseline without AI and its own multiple-comparison rules. The current study cannot provide that and its statistical budget is not shared.

Run `python -m pytest tests/test_analysts.py tests/test_analysts_rules.py tests/test_analysts_publisher.py tests/test_analysts_activation.py` in the synthetic environment. The publisher file checks the fact sheet against summaries written by the real statistics worker. The activation file covers the wizard and the early first run. Its wizard tests need Linux and a source checkout, and they are skipped inside the bare image. The release check in the [server guide](deploy/proxmox-vm/README.md#optional-analysts) runs that file with none skipped. For the browser check, start `tests/analysts_preview.py` and run `tests/analysts_browser.cjs`. Restart the preview before each run. Both use mock providers.
