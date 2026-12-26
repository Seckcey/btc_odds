# Apex Odds Paper handbook

[Repository](../../README.md) · [Start page for AI agents](../../AGENTS.md) · [To-do list](TODO.md)

Paper records what the market showed and works out what a rule could have done. All money in it is pretend. The only thing here that can cost real money is the optional AI analysts.

## Find the right page

| I want to… | Read |
|---|---|
| **Install and run** | |
| Run my own copy | [Run your own copy](launch.md) |
| Move a copy to the newest version | [Update a copy](update.md) |
| Try it with no network and no account | [Try it offline](rehearsal.md) |
| Use a new server with its own web address | [The server installer](../../deploy/proxmox-vm/README.md) |
| Check a copy, fix it, back it up or change its password | [Running a copy](operations.md) |
| **Use** | |
| Learn the five pages and the words on them | [Every page](dashboard.md) |
| Test my own recipe | [Test a recipe](dashboard.md#test-a-recipe--testsnew), or [from a script](script.md) |
| Get the prices and odds of past games for my own study | [Price history](price-history.md) |
| Look up a recipe | [The 33 recipes](recipes.md) and [recipe details](recipe-details.md) |
| Find out why a game was not counted | [Check a gap between games](quote-coverage.md) |
| Turn AI analysts on or off | [Analysts](analysts.md) |
| **Research** | |
| Make a first measurement | [Depth study](first-study.md) |
| Repeat another researcher's prediction | [Round-limit study](agent-study.md) |
| Run a careful comparison | [Research workflow](research.md), which ends in a [decision packet](research.md#hand-the-owner-a-decision-packet) |
| Check how the automatic study decides | [Research protocol](../../PAPER_RESEARCH.md) |
| **Build** | |
| Connect a tool, or look up a setting, command or address | [Settings, commands and API](interfaces.md) |
| Run the tests or find the code | [Verify and maintain](maintenance.md) |

## Hand it to an AI agent

Give the agent the repository and one of these. Both are complete as they are.

**A new copy**

> Read `AGENTS.md` in https://github.com/Seckcey/btc_odds and set up my own copy of Apex Odds Paper on [computer]. My time zone is [zone]. Ask me for whatever else that page lists, all at once. I will put the Kalshi key in place myself. Tell me when `check.py` says that everything works.

**An existing copy**

> Read `AGENTS.md` in https://github.com/Seckcey/btc_odds and update my copy of Apex Odds Paper on [computer] to the newest version. Keep all data, the sign-in and the running tests. Go back to the old version if the new one doesn't work. Tell me the old and new version, what `check.py` says and how many games were lost.

**A research question**

> Read `docs/practice/research.md` in https://github.com/Seckcey/btc_odds. Use only your own copy and never someone else's data. Pick one question. Before you run anything, write down your prediction and what would prove it wrong. Change one thing at a time. Report the result, the command that repeats it, the costs, the missing games and what you got wrong. Two simulations of one game count as one game.

## What starts by itself

| Part | Starts | Needs |
|---|---|---|
| Recorder and website | With the copy | The sign-in. A Kalshi key for useful prices. |
| The four accounts for calm prices, and Buy now or wait | With the next full game | Clean prices. Blank at first is normal. |
| Five-minute favorites | With the next full game | Nothing to set up |
| Cheap leaders | With the next full game | The Bitcoin prices of the last hours. A new copy has enough after about 3¼ hours. |
| Automatic research | With the copy | Many clean games, so an answer can take weeks. No AI account. |
| Price history | With the copy | Finished recordings. It also reads the ones from before. |
| Recipe tests | When you start one | A recipe, money and a size. Up to three at once. |
| Fair test | When you start one | One at a time |
| AI analysts | Only after you set them up and switch them on | Your own provider keys, a budget and real money |

A **game limit** caps what a test may spend in one game. **Pretend money** belongs to one account and is never topped up. The **analyst budget** is an estimate of real costs in a calendar month. Each copy has its own.
