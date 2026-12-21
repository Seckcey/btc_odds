# Apex Odds Practice handbook

[Repository](../../README.md) · [Launch a clean copy](launch.md) · [Dashboard](dashboard.md) · [Settings and AI](analysts.md) · [Troubleshooting](operations.md#routine-checks-and-recovery) · [Practice to-do list](TODO.md)

Practice records what the market showed and simulates what a rule could have done. A reviewer can use the evidence to examine assumptions in a real-money system. All positions and trade balances in Practice are simulated. Hosted AI calls can cost real money. No result can place a real order or change a real-money recipe.

## Start here

| I want to… | Read and do |
|---|---|
| Launch an agent's private copy from GitHub | [Launch](launch.md). Create a new directory and image, run seven services offline, sign in, submit a disposable Fair test and check replay. No production access or API account is needed. |
| Make a first measurement | [Depth study](first-study.md). Change one quote's size and reconcile both outcomes. |
| Check an independent researcher's prediction | [Round-limit study](agent-study.md). Reproduce seven caps and a follow-up cent test. The original stress prediction failed. |
| Record fresh observations over time | [Connected instance](launch.md#collecting-new-evidence). Use separate authorized data access and storage. REST and WebSocket coverage differ. |
| Back the leader with five minutes left | [Five-Minute Favorites](dashboard.md#five-minute-favorites--favorites). Compare 20 paper wallets on recorded and new games. Read [the method](../../PAPER_RESEARCH.md#five-minute-favorites) first. |
| Navigate all nine main views | [Dashboard](dashboard.md). See what runs continuously, what needs a plan and what each number means. |
| Explain a five-second pause | [Quote coverage](quote-coverage.md). Follow a game change and read each reason a round missed the initial screen. |
| Understand the rules under test | [Recipes](recipes.md). Look up 37 catalog keys, entry and exit rules, fill assumptions, timing, fees and accounting. |
| Run an independent comparison | [Research workflow](research.md). Register the question, define a comparison, measure coverage and hand over a [decision packet](research.md#hand-the-owner-a-decision-packet). |
| Check the automatic protocol | [Research specification](../../PAPER_RESEARCH.md). Follow study generation, screening, withheld data, confirmation and evidence limits. |
| Change who participates in AI work | [Analysts](analysts.md). Use **Settings** to save each selection or pause calls. Diagnose provider errors and interpret costs, blind ratings and ideas. |
| Integrate tools or debug a request | [Interfaces](interfaces.md). Look up environment settings, commands, authentication, HTTP routes, request bodies, conflicts and side effects. |
| Run a long study | [Operations](operations.md). Check workers, files, health, backups, recovery, upgrades and rollback. |
| Test a change or locate its source | [Maintenance](maintenance.md). Run the Python and browser suites and find the code behind each feature. |

## Handoff for another agent

Give the agent the [repository](https://github.com/Seckcey/btc_odds) and the following assignment on a prepared Linux development host.

> Read `docs/practice/README.md` and `docs/practice/launch.md` at the checked-out revision. Use your approved Linux workspace and local resource rules. Export only the Practice files listed there. Keep your project, image, containers, data and login separate. Do not inspect another instance, start the real-money app, access provider accounts, obtain secrets or run a public bootstrap.
>
> Record the commit and image ID. Complete the isolated smoke test and reproduce one worked example. Then choose a new, falsifiable question. Write down your prediction and what would disprove it before running the comparison. Change one factor, hold the input tape fixed and record paired outcomes, costs, missing evidence and counterexamples. Two simulations of one market count as one independent market.
>
> Report the finding, exact reproduction command, hashes, limitations, failed predictions and next diagnostic. Explain which assumption the real-money app owner could examine. Keep the data private. Do not change any real-money setting. Stop only your temporary resources after preserving evidence.

An authorized longer experiment requires an [independent connected instance](launch.md#collecting-new-evidence) on the assigned research host. Record the start time, study version, expected horizon and actual sample coverage. A GitHub clone contains no private market tape, funded provider account or customer credentials.

## What starts automatically

| Capability | Starts when | What it needs |
|---|---|---|
| Collector and dashboard | Core service starts | Private owner login and storage. Ongoing prices require data access. |
| Practice recipes, timing comparisons and fee testing | Core readers start | Complete, usable observations and subsequent results. A blank report at first is expected. |
| Automatic statistics | Discovery starts | Eligible sealed rounds. No AI account. Validation can take weeks. |
| Five-Minute Favorites | Favorites service starts | Nothing to set up. The live test begins with the next full game. The replay needs recorded index prices, targets, books and results. |
| Fair tests | Owner saves a plan | Budget, size, cap, duration, comparison and priority slots. One pending or active test per instance. |
| Hosted commentary and weekly ideas | Worker, schedule, controls and budget allow it | Separate provisioning, current prices and funded API access. The six analysts are independently selectable. |
| Real-money decisions | Owner reviews evidence independently | Separate execution evidence and a human decision. No automatic promotion. |

The **round cap** governs simulated purchases in one market. The **wallet** tracks paper capital across markets. The **analyst budget** estimates real provider costs in a calendar month. Each installation has its own ledger. Two independently funded instances using one provider project can share a provider quota while tracking different local allowances.

## Acceptance checklist

- [ ] Record the revision, image, project, network mode and storage. Verify seven healthy services and zero host ports in the offline rehearsal.
- [ ] Confirm login, six owner controls, a rejected missing CSRF token, one accepted plan, duplicate protection and a finish boundary. The example has 37 recipe copies and two slots.
- [ ] Check the reference replay, paired accounting and result hashes. Preserve discrepancies. Image IDs can differ across builds.
- [ ] For connected studies, verify both readers, sealed rounds, official settlements, fees, gaps and protocol version. Keep generated evidence separate.
- [ ] For approved AI work, check the saved revision, worker age, active models, budget and actual answers. A saved switch cannot prove provider access.
- [ ] Record the study status, backup location and owner. Stop the disposable project or hand off the continuing instance.

## Verification record

On 21 December 2026 two isolated clean GitHub exports returned identical synthetic replay and depth-study hashes. The second copy used [the Settings release](https://github.com/Seckcey/btc_odds/commit/4c036b92f26005be3a37cf29a111bfad06d64090). It completed the round-limit study, a database restore and an offline replay. See [the test runbook](maintenance.md) for the archive exception. The rehearsal collected no market data and ran no paid analysts.

The [public VM runbook](../../deploy/proxmox-vm/README.md) describes a different installation. Its fixed paths and host bootstrap are unsuitable for a second private lab.
