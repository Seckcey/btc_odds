# Five-Minute Favorites

Twelve paper wallets answer one question. Does it pay to back the leader five minutes before a 15-minute game closes?

The recipes combine a minimum gap between BRTI and the price to beat with a share of available cash. At $250 and $300 they try 5, 10, 25, 50 and 100 percent, and at $150 they try 5 and 10 percent. Each wallet starts with $100 in history and a separate $100 in forward. Winnings compound. Nothing is borrowed, reset or topped up.

## Rules

- **Decision.** At exactly close minus 300 seconds, take the newest valid BRTI price that had been received by then. Its source time and its receipt time must both be at most 3 seconds old. Buy YES when BRTI is above the price to beat and NO when it is below. A gap equal to the threshold qualifies.
- **Price to beat.** History uses the strike stored beside the last REST book received by the cutoff. Forward uses the market row it had already read. A strike learned later is never used.
- **Order.** One immediate-or-cancel order per recipe and game, in whole contracts. It arrives 250 ms later and fills only from the offers displayed at that moment, up to its limit price. The limit is the lowest price that gives the largest displayed purchase the budget can pay for in full, fees included. The shared `PaperBroker` handles fills, partial fills and fees.
- **Proof of the feed.** A quiet market is fine, and an unchanged book has no age limit. What counts is that the feed was running. Each of the two books, at the cutoff and at arrival, must have come from an update delivered within 1.5 seconds. The very next update must then arrive on the same connection with the next sequence number, just as promptly and no later than 5 seconds after the cutoff. Its prices are never used. Otherwise the order is a miss. A break or a fee change while the order travels also cancels it, even if a new book follows in time.
- **Exit.** Hold until the exchange's final result. There are no other filters, stops or targets.

## Two experiments

| | History | Forward |
|---|---|---|
| File | `history.db` | `forward.db` |
| Games | Every recorded market that opened before the boundary, in order | Every game that opens at or after the boundary |
| Boundary | Frozen at the first start | The next quarter hour after the first start |
| Cash from a win | Available from the exchange's settlement time | Available once the worker has seen the final result, never before the close |

Restarts resume both files. Every game and its entries are saved in one transaction with one row per recipe and game, so a repeated purchase is impossible. The database itself refuses later changes. An open entry can be paid once, and nothing else can be edited or deleted.

**Settlement time.** History needs the exchange's own settlement time. If it is missing, or lies before the close, the game is excluded for every wallet as `settlement_time`. The close is not a substitute. The money was not there yet at the close, and using it would let a later purchase spend a win too early. A game without a final result is excluded as `unsettled`. Both wait up to a day for the collector to fill them in. A market that only an old import knows is decided at once, because nothing more can arrive for it.

**Frozen rules.** [rules.py](rules.py) fingerprints the settings, the Favorites decision and wallet code, and the shared code behind them. That is all of `economics`, `orderbook`, `paper_broker`, `quiet_worker` and `time_utils`, and the few functions used from the collector, storage, lab and discovery modules. If any of it changes, even a comment, the worker refuses to open the old wallets. Keep the old folder and use a new one. The one exception is taking a recipe out. The old code then goes into `EARLIER`, so the other wallets keep their money, games and start date. The entries of the recipe that left stay in the file, and nothing reads them. Reports, reason texts, the page and the evidence pack are not part of the fingerprint.

If the worker is away at a cutoff, or cannot decide within 5 seconds of it, qualifying recipes record a miss. They never trade late.

## What the counts mean

- **Evaluated.** The signal is known. If a recipe qualified, its order could be simulated.
- **Unpriced.** The signal is known, but the book or the fee cannot prove what an order would have done. Each qualifying recipe records a missed entry.
- **Excluded.** The signal itself cannot be established. The reason is counted.
- **Missing.** No market record exists for that quarter hour.
- **Budget too small.** The share of cash could not pay for one contract at the latest opportunity that had a usable book. The wallet keeps following its rules and can buy again when a cheaper contract appears. `budget_too_small` counts these skips.
- **Bankrupt.** No cash is left and nothing is open. A balance under $1 is not bankrupt. The rules hold back a cent, so a losing wallet normally ends with a budget that is too small instead.

Open positions count at cost, so `balance` is always the start plus `net`. Drawdown follows the balance after each settlement.

## Limits

- Paper fills cannot show queue position, hidden liquidity or the effect of the order on the market. Each wallet sees the full displayed depth, so the 12 results cannot be added together. Results at large balances are optimistic.
- A 5 or 10 percent budget often buys only a few contracts, and a small wallet may be unable to buy one.
- Games with bad recordings are not random. Fast markets may be missing more often.
- Some quiet games are lost too. After about 2.5 silent seconds the collector asks for a new snapshot. If that uses up a sequence number, the recording cannot prove that no update was lost, and the game counts as `book_unconfirmed`.
- History was recorded before these rules were chosen, and 12 recipes on the same games will differ by luck. The largest historical return is not evidence by itself. Forward results carry more weight.
- History needs raw BRTI, a recorded strike and, for a qualifying game, a complete WebSocket book. Older package data has none of these and is excluded.
- Forward learns results from the collector. After a long collector outage a position can stay open until its market row is final.

## Integration

1. **Service.** Both Compose files define `favorites`. It has no network, port, key or extra setting. One container runs forward and starts the history replay as a low-priority child. Deploying it starts forward at the next quarter hour.
2. **Folders.** It reads `raw` and `state` read-only and writes only `favorites`. Create `favorites/report` under the data root as UID 1000 first. Never delete the two database files. `favorites/PAUSE` stops only the history replay.
3. **Health check.** `/favorites/report/forward.json` is under 45 seconds old.
4. **Dashboard.** The website shows it at `/compare/favorites` behind the normal sign-in and mounts only `favorites/report`, read-only. [api.py](api.py) serves the data. [page.py](page.py) and [favorites.js](../static/favorites.js) belong to the recorder's old pages.
5. **Routes.** `GET /api/practice/favorites` returns both comparisons. `GET /api/practice/favorites/<history|forward>/<recipe>` returns the balance line and the last 200 opportunities. `GET /api/practice/favorites/evidence` returns a text pack for an AI analyst. Money is a decimal string.
6. **Analysts.** [evidence.py](evidence.py) builds that pack from named aggregates, including each wallet's starting balance and whether it is bankrupt. The analyst container mounts the same report folder read-only and can print it. No scheduled analyst request reads it, so the frozen prompts, scores and budgets stay as they were. See [how to use it](../../../docs/practice/analysts.md#evaluate-five-minute-favorites).

The [server guide](../../../deploy/proxmox-vm/README.md#add-five-minute-favorites) covers deployment and rollback.

```bash
python -m pytest tests/test_favorites.py tests/test_favorites_worker.py tests/test_favorites_page.py
```

The first two files need Linux, as the other practice readers do. The [browser check](../../../docs/practice/maintenance.md#browser-fixtures) is `tests/favorites_browser.cjs`.
