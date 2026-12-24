# Apex Odds · Bitcoin in 15-minute games

Apex Odds Paper records Kalshi's 15-minute Bitcoin games (`KXBTC15M`) and tests buying rules on them with pretend money. It runs on your own Linux computer, keeps all its data there and never places an order.

**AI agents: start with [AGENTS.md](AGENTS.md).** It names the one guide you need, what to ask the owner and what "finished" means.

| I want to… | Guide |
|---|---|
| Run my own copy | [Run your own copy](docs/practice/launch.md), about 10 minutes |
| Move my copy to the newest version | [Update a copy](docs/practice/update.md). Data and running tests stay. |
| Try it without a Kalshi account | [Try it offline](docs/practice/rehearsal.md) |
| Put it on a new server with its own web address | [The server installer](deploy/proxmox-vm/README.md) |
| Learn the pages | [Every page](docs/practice/dashboard.md) |
| Fix a problem | [Problems and fixes](docs/practice/operations.md#routine-checks-and-recovery) |
| See everything else | [Handbook](docs/practice/README.md) |

![My tests, with invented prices](docs/practice/images/my-tests.png)

## What it does

| Page | What it answers |
|---|---|
| **My tests** | How is the current game going, and how are my own recipes doing? Up to three tests run at once. |
| **Compare** | Which of the 57 practice accounts did best? Does one recipe beat another with the same money and games? |
| **Games** | Which games had bad prices, and why? |
| **Research** | Has the app found a better mix of recipes by itself? |
| **Settings** | Is every part working? Are the optional AI analysts on? |

Everything keeps running with the browser closed. Most games end with no purchase, because the recipes are picky. Finding no winner is a normal result.

## What you need

- A Linux computer that stays on, with Docker, 4 cores and 8 GB of memory.
- Disk space. Recordings grow by about 2.5 GB a day, so 100 GB lasts about five weeks.
- A read-only Kalshi API key. Without one, the recorder gets only slow public prices, and no recipe can use those.
- No AI account. The six [AI analysts](docs/practice/analysts.md) are optional, start switched off and cost real money.

## What it does not do

- **It never trades.** There is no code in Paper that can place an order, and a good result never switches on real trading.
- **It is not advice.** Pretend buys can fill better than real ones. [How they differ](docs/practice/dashboard.md#how-pretend-buys-differ-from-real-ones).
- **It never fills in missing prices.** A game with a gap of five seconds or more is not counted.

[Apex Live](apex_live/README.md) is a separate app in this repository that trades real money. It is not part of a Paper copy, and Paper has no access to its keys, money or controls.

## For developers and researchers

- [Run the tests and find the code](docs/practice/maintenance.md)
- [Use a copy from a script](docs/practice/script.md), and [all settings, commands and addresses](docs/practice/interfaces.md)
- [Price history](docs/practice/price-history.md): prices, odds and the distance from the target of every recorded game, in 30-second steps
- [Recipe details](docs/practice/recipe-details.md): order timing, fees, fills and the limits of each comparison
- [How to run a careful experiment](docs/practice/research.md) and [the full research protocol](PAPER_RESEARCH.md)
- [To-do list](docs/practice/TODO.md)
