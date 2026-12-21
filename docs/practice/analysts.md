# AI analysts, controls, costs and comparison

[Handbook](README.md) · [Exact setup file and scheduling protocol](../../PAPER_RESEARCH.md#optional-analysts) · [Control API](interfaces.md#analyst-requests)

The local statistics engine does its research without AI. The optional analyst worker asks several providers to interpret the **same** frozen evidence. An enabled analyst can also propose ideas from the existing catalog. No analyst can place orders, alter the figures, send a Fair test plan or change the automatic study.

## Change who participates

Sign in to **Practice** as the owner. Open **Settings** (`/#settings`). Choose an analyst's **On** or **Off** button. It saves immediately. You can use the keyboard. There is no separate save step. Open **Research → Analysts** to see the same switches, score the briefings and review the ideas. The two views share the controls and the server's saved revision. A refresh or restart preserves saved choices when the same data directory is mounted.

| Dashboard name | Exact model ID | Dedicated provider credential | What one key covers |
|---|---|---|---|
| Astra 6.3 | `gpt-6.3-astra` | OpenAI · `openai.key` | Astra and Sol |
| Sol 6.2 | `gpt-6.2-sol` | OpenAI · `openai.key` | Same provider, separate switch |
| Opus 5.6 | `claude-opus-5-6` | Anthropic · `anthropic.key` | Opus and Fable |
| Fable 5.2 | `claude-fable-5-2` | Anthropic · `anthropic.key` | Same provider, separate switch |
| Gemini Neon | `gemini-4-neon` | Google · `google.key` | Neon and Carbon |
| Gemini Carbon | `gemini-4-carbon` | Google · `google.key` | Same provider, separate switch |

These are hosted APIs with no local model or automatic substitution. A developer's chat subscription does not pay for this app's API traffic. Paper balances are simulated. API usage can incur actual charges.

- **Pause all calls** preserves the individual choices. **Resume calls** makes selected models eligible again. You can change individual choices while paused. These controls leave statistical research running.
- **Off** invalidates pending work for that analyst. Work already sent can still incur charges. Its late answer cannot be used after cancellation. Turning the model back on does not restore the old ticket. A stale page can switch off, but switching on needs the current revision. Refresh after a conflict.
- **On** means eligible at the next applicable batch. It does not buy credits, prove entitlement or force another batch today. With one funded provider, select its models and leave the others off until you want them participating. The app does not inspect or replenish credit balances.
- **Worker status unknown** means a report is absent or old. The service could still be sending. The owner controls remain usable without a fresh report. If saving fails, read back the stored switch. Wait for confirmation before assuming it changed.
- The worker profile, valid setup files, a usable summary, budget room, master state and each model's choice are independent requirements. A fresh control database has all six individually off. An existing installation always reflects its own log. Saving a new key never changes those choices.

### What changes when Opus is upgraded

Opus 5.6 takes the same place in **Settings** as Opus 5.5. If Opus was on, it stays on. If it was off, it stays off. Fable has a separate switch. Leave Fable off to skip it without affecting Opus.

Earlier spending still counts this month. Earlier answers and ideas still name the model that produced them. Opus 5.6 earns its own scores starting with its first eligible briefing. It cannot take credit for an older answer or run a second time just because you installed the update.

Refresh any page that was open during the upgrade. The dashboard can take a moment to receive the new worker report. **Unverified** means the app still needs a response from the new model. If the next scheduled call fails, check the Anthropic API account's model access and credit balance. Keep key values private.

For a self-hosted copy, see [upgrade behavior and settings](../../PAPER_RESEARCH.md#upgrading-the-opus-analyst).

## Provisioning a separate instance

**Skip this entire step for an offline rehearsal or statistics-only lab.** The example in [Launch](launch.md) uses no paid models. Keep every installation's credentials, control log, ledger and monthly allowance independent. An app budget is enforced by one ledger. Two instances sharing a provider account do not share a single app limit.

1. Get the instance owner's permission for provider data sharing, desired models and total spend. Verify current pricing and entitlement, including any returned model versions. Use dedicated keys. Record rates, caps and approval dates in the local setup file. The [versioned hand configuration](../../PAPER_RESEARCH.md#setting-it-up-by-hand) describes every field. Never use example placeholders as real rates.
2. For a separately authorized **connected** lab, keep `KALSHI_ANALYST_SETUP=$RUN/analyst-setup` outside the exported app. Use a private directory owned by UID 1000, mode 700, with regular key files and `settings.json` mode 600. Use the provider's key name shown above. An omitted provider can stay unconfigured. Enter credentials using the operator's secure process. Never pass keys in a command argument, screenshot, test, issue, model prompt or Git file.
3. Confirm `$RUN/data/analysts/control`, `analysts/worker/report` and `discovery/report` exist and are accessible by UID 1000. Use the connected `pc` function from Launch. Check `pc --profile analysts config -q`. Start only this service with `pc --profile analysts up -d --no-build --no-deps --wait analysts`. Check `pc --profile analysts ps`. The service needs outbound provider access. It has no public port or exchange key.
4. In Settings turn on only the intended analysts. Verify the next run, provider state, allowance and actual published day. A health check proves recent publication only. Stop this optional service with `pc --profile analysts stop analysts` when retiring it. Include the profile when stopping the whole instance.
5. For an existing dedicated server follow the [server procedure](../../deploy/proxmox-vm/README.md#optional-analysts). Its [interactive wizard](../../deploy/proxmox-vm/analyst_setup.py) has a fixed server path and accepts no alternate path. **Do not run that wizard on a host shared with another study to configure a sandbox.** It hides input, checks format locally and requests confirmation. Blank skips a new provider or retains an existing key. Replacing a key requires a new response to establish its access. The previous status may persist until then. The worker reloads files without a restart.

### Private, visible and first-run behavior

Manual settings default to a private check (`shadow` true), weekly ideas off and no early run. Private checks are paid calls. The page shows counts, reliability and spending while hiding responses. Fourteen private days are a review checkpoint. Visibility requires the operator to change the setting.

The dedicated server wizard creates a **visible** configuration with weekly ideas and an early initial batch, 6,000 maximum output tokens, low reasoning and a **$15 combined monthly allowance**. Each model's own $15 ceiling is nested within the shared allowance. This is a specific wizard configuration. Another installation needs its own approval. The [dated rate sheet](../../PAPER_RESEARCH.md#setting-it-up-with-the-key-wizard) is illustrative and can become stale.

The early run applies only when the ledger has no prior batch. The ready set must remain stable for about 60 seconds. The frozen report must have at least five minutes of validity left, and missing recent reader checks can add up to ten minutes of waiting. If normal scheduling records the day first, the early path cannot duplicate it. Later runs normally start at **7:05 AM Pacific**, with a second assignment on Mondays when ideas are enabled and visible. The regular start window is 30 minutes. A 30-minute deadline, the sheet's own expiry and remaining send time constrain dispatch. When a batch is closed, adding credits or toggling a switch cannot replay it. Check the next scheduled time.

### What leaves the instance

The worker reads the local aggregate discovery summary and creates a bounded [fact sheet](../../src/kalshi_btc_lab/analysts/facts.py). Its entries include counts, rounded paper figures, comparable earlier values, study stage and number, protocol prefix, verdict and timing codes. Fixed instructions specify allowed answers and a schema. Weekly calls add the approved recipe vocabulary. Excluded items include account credentials, user identity, balances, raw books, market tickers, private owner ratings and the selected challenger. Each provider receives its own authenticated request. No browser receives those credentials.

The [adapters](../../src/kalshi_btc_lab/analysts/providers.py) call OpenAI Responses, Anthropic Messages or Google generateContent. The worker checks returned version, structure and timing, then verifies referenced fact IDs, windows, directions, arms, comparisons and claims. The page uses local wording and verified numbers. Invalid or missing answers get a labeled statistical fallback. A rejected answer can still cost money.

### Read the status and budget

| What you see | Meaning and operator action |
|---|---|
| Setup needed | Inspect file placement, owner, modes, key availability, approved model, rate fields and limits privately. |
| Unverified | No qualifying provider outcome yet. Wait for the first eligible run and check the next report. |
| Connected | A provider supplied a response. Look at **Last result** separately for valid versus rejected content. |
| Check connection | The latest qualifying job failed. Check the provider's own project access, API funding, rate limits and request configuration. A refusal code alone cannot prove an empty balance. |
| Queued, waiting or retry | A batch is open. At most one retry is permitted for a confirmed pre-execution failure, rate limit or supported overload. The delay is at least 30 seconds and honors a longer retry header when time allows. |
| Late, skipped or cancelled | Check deadline, input age, budget, control changes, model configuration and provider access. Never manually duplicate an uncertain send. |
| At least, unknown or an amount held | A request may be billable but its final token usage is unconfirmed. Reconcile privately against provider records. Never delete the ledger to free budget. |

The worker reserves a conservative cost before dispatch and accounts by Pacific calendar month. Confirmed cost uses uncached input, cached input and output token counts at the saved per-million rates. If no cached rate is configured, cached input uses the input rate. Unknown charges hold a reservation. No new request starts when it would exceed the shared or per-model allowance. This can leave some unused dollars at month end. A provider invoice can differ because of taxes, pricing changes, extra billable categories or unconfirmed usage. The app does not change provider billing policies.

Read **This month**, **Enabled estimate**, **All six estimate** and **30-day estimate** separately. Projections substitute recent comparable answered calls for illustrative token counts after sufficient examples. A 30-day projection is neither the calendar-month balance nor a guaranteed bill. Refusals do not make answers appear cheaper.

### Does a failed connection mean the key is wrong?

**Check connection** means the last qualifying job failed. The saved result is intentionally short. Check the provider dashboard for the specific project and time before changing a key. Never put a key or an unfiltered error body in chat or a ticket.

- **HTTP 429** is treated as busy or limited. For Gemini, check [project rate limits](https://ai.google.dev/gemini-api/docs/rate-limits) and [the active project in AI Studio](https://aistudio.google.com/rate-limit?timeRange=last-28-days). A new key for the same project shares its quota. Look at requests, tokens, daily and spending limits and billing. A 429 alone doesn't identify the exact limit or prove an invalid key.
- **HTTP 401 or 403** indicates a credential or permission refusal. Check project, access restrictions, model entitlement and revocation privately. **HTTP 404** is treated as unavailable. A generic **400** might involve the request or account. Avoid inferring an exact billing balance from the status code.
- **No answer after a timeout** can leave a charge uncertain. Check the ledger and provider records before another attempt. Switching a model off preserves its old connection status and history. After correcting a problem the next eligible scheduled answer supplies the new evidence. Avoid repeatedly toggling it.
- A successful developer CLI session can use a different account or subscription. It does not test the application's API key. For exact classification see [the provider adapter](../../src/kalshi_btc_lab/analysts/providers.py).

### Google promotional credits

For a Gemini API key, match the key's **project** in AI Studio to its **Cloud Billing account** and then to the account where the eligible developer credit was applied. A consumer subscription or a balance in a different project or billing account does not establish API access. Check [Developer Program benefits](https://developers.google.com/profile/help/benefits?hl=en) for the claim and renewal rules.

Google's [billing documentation](https://ai.google.dev/gemini-api/docs/billing) and [developer FAQ](https://developers.google.com/profile/help/faq) describe an extra condition for Prepay. A positive prepaid balance is required to use eligible promotional Cloud credits. Eligible promotional amounts are used first while that condition holds. The requirement is specific to Prepay. Check the current plan before funding anything. If a billing change is appropriate, the account owner must decide the payment and any recurring top-up separately. The Practice budget does not fund Google or alter its account limits.

## How to compare models

1. Open **Research → Analysts**. A morning stays pending until all participating jobs close. With at least two valid responses, read the anonymous entries beside the statistics template. Give each a usefulness score of 1–5 before revealing names. An early reveal ends the blind comparison. With only one answer its author can be inferred.
2. Decide your rubric first. For instance, reward an accurate limitation, an actionable check grounded in the supplied numbers, and a willingness to abstain when evidence is missing. Penalize unsupported claims. Keep that rubric unchanged through the comparison.
3. **How do they compare?** uses a 30-day window. Inspect correctness of references, agreement with the recorded verdict, unsupported claims and usefulness separately from availability, latency and cost per valid answer. Usability ratings enter on jointly scored days. Reliability and costs count immediately. Unrevealed accuracy may be held for seven days to preserve blinding.
4. Head-to-head comparisons use overlapping answered mornings and require at least ten. An answered job can be valid or rejected. Off, paused and unconfigured opportunities are excluded. Keep failures in the availability denominator. The whole-group comparison can have fewer shared days than any particular pair. A new confirmed version, prompt, reasoning setting or output allowance starts a new history. Do not splice histories.
5. On eligible Mondays, each model may propose up to three structured ideas. Equal normalized recipes are grouped. Each proposer keeps credit. Review the mechanism, expected effect and requested extra data, then approve, park or reject with a matching reason. An unsupported extra needs a new protocol. Review history is retained. Approval recommends a catalog change for separate review. It starts no simulation.
6. **Paper results · Pending** is intentional. This version has no automatic head-to-head future trading contest for model suggestions. Test an eligible suggestion as an independently registered paper hypothesis. Preserve equal slots, fixed future windows, matched fills and fees, a frozen non-AI benchmark and a separate allowance for repeated statistical testing. [Use the decision packet](research.md#hand-the-owner-a-decision-packet). Never call a useful explainer the most profitable model.

## Evaluate Five-Minute Favorites

The [Five-Minute Favorites](dashboard.md#five-minute-favorites--favorites) results are available to analysts as a **separate evidence pack**. The scheduled morning sheet is unchanged. Adding these figures to it would change the frozen prompt, restart every analyst's comparison history and use part of the monthly budget, so that needs its own review.

1. Open **Five-minute favorites** and choose **Copy evidence pack** or **Download as text**. Both only prepare text. No provider is contacted and nothing is charged.
2. Give the same pack to each analyst you want to compare, in a tool you already use. Whatever that tool costs is separate from this app and its budget.
3. The pack contains the rules, six fixed questions, both experiments, all 20 combinations with their starting balance and any bankruptcy, coverage and reasons for lost games. It has simulated balances and leaves out market tickers, credentials, usernames and your ratings. Read it before sharing it outside your own accounts.
4. Keep the `digest` and `made` time with each answer. Two answers can be compared only when their digests match. Check every quoted figure against the page.
5. Treat an answer as commentary. It does not enter blind scoring, the idea queue, the ledger or the current study, and it cannot change a wallet.

An operator can print the same pack inside the running analyst container, which mounts `favorites/report` read-only at `/input/favorites`. This also makes no provider call.

```bash
pc --profile analysts exec -T analysts python -m kalshi_btc_lab.favorites.evidence /input/favorites
```

The dashboard container has the same folder at `/data/favorites`, so this works there without the analyst profile.

See [scoring](../../src/kalshi_btc_lab/analysts/scores.py), [idea validation](../../src/kalshi_btc_lab/analysts/ideas.py), [saved choices](../../src/kalshi_btc_lab/analysts/control.py) and [dispatch and reconciliation](../../src/kalshi_btc_lab/analysts/engine.py).
