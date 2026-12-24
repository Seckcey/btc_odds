# Price history

[Handbook](README.md) · [Use a copy from a script](script.md) · [Check a gap between games](quote-coverage.md) · [Research workflow](research.md)

What did an Up or a Down contract cost at every moment of a game, and how far was Bitcoin from the price to beat? The program `price-history` saves that for every game, so that you can look for new recipes in past games.

It works from the recorder's finished files. It never touches the recorder, has no network and no Kalshi key, and changes no practice account and no running study. No recipe uses it.

## What it saves

Everything is in the copy's folder `data/price-history`. On a server that is `/srv/kalshi-btc-lab/data/price-history`.

| File | What it holds |
|---|---|
| `samples.sqlite3` | **`samples`**: one row at the opening and every 30 seconds until the close, 31 in a recorded game. **`games`**: one row for every quarter hour since the first recording, with its coverage. Failed games are in there too. **`columns`**: what every column means, with its unit. |
| `results.sqlite3` | **`results`**: who won, the final average and when the game was settled. **`returns`**: what an order at each sample would have made after fees. |
| `changes/date=YYYY-MM-DD/<ticker>.csv.gz` | Every single price change of one game, not only the 30-second steps |
| `report/status.json` | How far it is |

**The results are in a file of their own on purpose.** A study that opens only `samples.sqlite3` can't see how a game ended.

**A row holds only what the recorder had received by that second.** Nothing that is five seconds old or older counts as a price. Then the field is empty (`NULL`), and it stays empty. An empty field means unknown, never zero.

### The columns in `samples`

| Group | Columns | Good to know |
|---|---|---|
| Time | `elapsed`, `left`, `at` | All columns of a row belong to the same moment. |
| Price to beat | `target`, `target_received_at` | It can arrive late. Until then everything that depends on it is empty. The ticket prices are still there. |
| Bitcoin | `price`, `gap`, `gap_abs`, `gap_percent`, `price_change_…`, `volatility_60s`, `high`, `low` | `gap` is the price minus the price to beat, so it is negative below it. |
| Final average | `settle_average`, `settle_count`, `settle_gap` | Only in the last minute, because the average of that minute decides the game. |
| Time on each side | `seconds_up`, `seconds_down`, `crossings` | |
| Ticket prices | `up_buy`, `up_sell`, `down_buy`, `down_sell`, `spread` and the sizes | In cents per contract. `quotes` says whether they were `ok`, `one_sided`, `empty` or `missing`. |
| Odds | `up_odds_quote`, `down_odds_quote`, `up_odds_trade`, `down_odds_trade` | Two different calculations. `quote` is the middle between buying and selling. `trade` is the last price that someone paid, which can be old. |
| Bigger orders | `…_depth_…`, `…_fill_…`, `…_slippage_…`, `…_fee_…` | For 1, 10, 50 and 100 contracts. Empty if the offers shown were not enough. |
| Trading | `trades_…`, `contracts_…`, `up_contracts_…`, `down_contracts_…`, `quote_changes_…` | In the last 30 and 60 seconds |
| Recording so far | `pause_so_far`, `breaks_so_far`, `reconnects_so_far`, `late_so_far` | Whether you could trust the prices at that moment |

The `columns` table explains each one.

### Which games to use

`state` in `games` says how good a recording is:

| `state` | Meaning |
|---|---|
| `clean` | No break, and no pause of five seconds or more |
| `gaps` | Recorded, but with a break or such a pause |
| `no_recording` | The game is known, but no order book was saved |
| `damaged` | A file can't be read |
| `no_market` | There was no single 15-minute market |

`readers_clean` is something else. It says whether the two practice readers saw the game without a gap, which [Games](quote-coverage.md) shows. A game can be clean in one and not in the other.

## Look at a game

This prints the newest finished game in 30-second steps. For another one, run `export GAME=` with its ticker first.

```bash
# step: show
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
pc exec -T price-history python -m kalshi_btc_lab.price_history.show ${GAME:-}
)
```

Add `--changes` behind it for every price change, or `--result` for how the game ended.

## Read it from a script

The [script page](script.md) says to stay away from the databases. These two are the exception, because they are made to be read. Plain Python on the computer is enough. Open them read-only and close them soon, because the program can't save while you hold one open.

This picks the games first and looks up the results last. Change the numbers in the first question to try an idea of your own.

```bash
# step: read
(
set -euo pipefail
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")/data/price-history"
python3 - <<'PY'
from contextlib import closing
import sqlite3

def ask(file, question):
    with closing(sqlite3.connect(f"file:{file}?mode=ro", uri=True, timeout=30)) as db:
        return db.execute(question).fetchall()

# Without the results: 5 minutes before the end, Bitcoin is $50 or more above the price to beat, and Up costs 90 cents or less.
picked = ask("samples.sqlite3", """
    SELECT s.ticker FROM samples s JOIN games g ON g.ticker = s.ticker
    WHERE g.state = 'clean' AND s.elapsed = 600 AND s.gap >= 50 AND s.up_buy <= 90""")
states = dict(ask("samples.sqlite3", "SELECT state, count(*) FROM games GROUP BY state"))

# Only now the results: what 10 Up contracts, bought at that moment, made after fees.
made = dict(ask("results.sqlite3", "SELECT ticker, up_10 FROM returns WHERE elapsed = 600"))
known = [made[ticker] for ticker, in picked if made.get(ticker) is not None]
print("Games", states)
print(f"{len(picked)} fit, and {len(known)} of them have a result")
print(f"Won {sum(m > 0 for m in known)}, lost {sum(m < 0 for m in known)}, made {sum(known):+.2f} dollars in all, pretend money")
PY
)
```

`SELECT * FROM columns` lists every column of a file with its table, unit and meaning. Both files have that table. Does it say `unable to open database file`? Then no game is saved yet. If it says `locked` or `readonly`, ask again a minute later.

**For an honest study:** write down the question before you open the results. The 31 rows of one game are still one game. Count the games that failed, and say how many there were. [How to run a careful experiment](research.md).

## What the numbers can't tell you

- **When the price to beat came out.** `target_known_at` is when the recorder first had it. The recorder asks every two seconds, so Kalshi can have shown it up to about two seconds earlier. Nobody using this copy could have known it before that time.
- **What you would really have got.** The prices are offers that were shown, not buys that happened. `fill` and `returns` assume that you got all of them at that very moment. Real orders arrive later, others are faster, and offers disappear.
- **The odds on kalshi.com.** The recorder doesn't save what the website displayed. Both odds here are calculated from offers and trades, so call them that.
- **A forecast.** There is no model in here, only what the market and Bitcoin did.
- **Block trades.** They are left out of the trades, the contracts and the last trade.
- **When you could have known an old result.** For games from before you had this program, `seen_at` is only when it first read the result. Use `settled_at`, the exchange's own time.

It has not been checked against weeks of real recordings yet. [What is still open](TODO.md#still-to-check).

## New games and old recordings

- **A new game** is saved once the recorder has packed its files, usually one to five minutes after it ends. The result follows when Kalshi has settled it.
- **Old recordings count too.** The recorder keeps everything, so the program also works through all games that this copy recorded before you had it. It starts with the newest and does this only while the computer isn't busy (a load below 3.5). In a test with very busy invented games (605,000 messages each), one took about 12 seconds.
- **What was never recorded stays missing.** An hour after its end it gets a row in `games` that says so, and no prices.
- **Before anyone deletes old recordings,** look at the status. A game that is saved here stays, even without its recording. One that is still waiting is lost. Other programs need the recordings too, so [ask the owner first](operations.md#routine-checks-and-recovery).

```bash
# step: status
python3 -m json.tool "${PAPER_PARENT:-$HOME/paper-work}/current/data/price-history/report/status.json"
```

`state` says in words what it is doing. `saved` counts the finished quarter hours and `waiting` those still to do. `newest` and `oldest` are the opening times of the saved games. The same is under **Settings**, System check.

## Pause it

It takes at most half a processor core and lets everything else go first. To pause it anyway, create an empty file. Delete it to go on. Nothing is lost meanwhile, as long as the recordings stay.

```bash
# step: pause
touch "${PAPER_PARENT:-$HOME/paper-work}/current/data/price-history/PAUSE"
```

It also stops by itself while less than 2 GB of the disk is free. In the same test it added about 4 MB a day, next to about 2.5 GB of recordings. Real prices change more often, so expect somewhat more. A [backup](operations.md#backup-and-restore) includes it.
