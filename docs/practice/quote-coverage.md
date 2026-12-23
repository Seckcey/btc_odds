# Check a gap between games

[Practice handbook](README.md) · [Research protocol](../../PAPER_RESEARCH.md) · [Operations](operations.md)

A game lasts 15 minutes. A price pause is time without a usable quote in a Practice reader. The exchange can still be trading during that pause. A moving chart, an HTTP health check and a public trade print each answer a different question. None can show what bids and offers were available to a particular reader at a missing instant.

## Why the price to beat can be blank

The **price to beat** is the Bitcoin target for the game. The Up and Down quotes tell you what a contract costs. Those can arrive at different times. Kalshi provides [market details](https://docs.kalshi.com/api-reference/market/get-market) and [order book prices](https://docs.kalshi.com/api-reference/market/get-market-orderbook) separately.

For example, a quote can arrive one second into a game while its target is still blank. Practice can record that quote once it verifies the active game and the allowed price increments. The [round display](../../src/kalshi_btc_lab/round_view.py) leaves the target blank until it receives a valid value. It never copies the previous game’s target. A missing target alone does not fail the five-second quote check. A recipe that requires the target still needs it before it can act.

## Read one round

Open **Games** (`/games`). It lists the failed games from the last 96, newest first, with the main reason for each. Times use the time zone in the copy's settings. Choose a game to compare what the two readers saw. Quiet and Comparisons read the same recorded feed independently. A shared pause means both recorded at least five seconds without a usable price. Their worst pauses need not have happened at the same instant.

| What you see | What it establishes | What to check next |
|---|---|---|
| Late first book | The first recorded order book was already at least five seconds late. | Compare the scheduled opening with market selection, the subscription change and the first snapshot. |
| Earlier first book and a long pause | A first message arrived within five seconds. The reader still missed usable prices somewhere in the round. | Look for delayed quotes, a fresh snapshot, an interrupted stream, unavailable fees or reader delay. The first message itself may have been unusable. |
| One reader affected | The two readers recorded different coverage. | Check that reader's health and restart history. Look at both records before blaming the exchange. |
| Missing or ambiguous market | There was no unique, valid 15-minute market for the slot. | Check the series, open and close timestamps and any corrected market definition. |
| Missing, partial or empty record | A reader could not establish uninterrupted coverage or had no usable samples. | Check collection start, file availability, restarts and the time of the last report. |
| Break in the book | A reader could not apply the recorded sequence reliably. | Find the next valid snapshot. A subsequent recovery does not fill an earlier hole. |

For a fully observed round, the longest pause includes the time from opening to the first good sample, time between good samples and time from the last good sample to close. The [reader](../../src/kalshi_btc_lab/quiet_worker.py) checks the age of both the receipt and the exchange quote, sequence, usable book and confirmed fee. A stale update cannot count as a fresh sample. The [initial screen](../../src/kalshi_btc_lab/discovery/source.py) requires both readers to pass all checks, including a longest pause **strictly below five seconds**. Exactly 5.000 seconds fails. A partial observation is also a failure. A reader can mark the same game partial and record a pause if fresh prices resume after an interruption of at least five seconds. Count that game once. A delayed message or reconnect by itself does not disqualify a round.

For example, if a game opens at 12:00:00 and the first usable price arrives at 12:00:05.100, that opening alone is enough to fail. If the first price arrives at 12:00:00.400, a later gap from 12:06:01 to 12:06:07 still fails. Do not reuse the previous game's last price, insert an estimated quote or rewrite either reader's records.

This view explains the first screen. The [replay](../../src/kalshi_btc_lab/discovery/execution.py) can still reject a round for issues with the archived book, receipt timing or settlement. Exclusion means the evidence is incomplete. Keep the round in the coverage count and out of any claim of a win, loss or zero return.

## When the list updates

The [networkless research service](../../src/kalshi_btc_lab/feed_quality.py) reads the calendar, both readers’ observations and the first saved book from completed archives. The main reader is Quiet. The trial reader is Comparisons. It writes a small file to `/research/report/rounds.json` about once a minute. The signed-in [dashboard endpoint](interfaces.md) reads that file from `/data/discovery/rounds.json`. It has no need to open a second copy of either reader’s database.

After a game closes, give the readers at least 30 seconds to finish recording. If either record is missing, the reporter checks about every 15 seconds for up to three minutes after close. After that a missing record counts as a failure. If the report stops updating, the page warns that a report older than three minutes is out of date. If the report cannot be read, the page retries. A missing report says nothing about the number of clean rounds.

The saved summary uses whole milliseconds rounded down. The page shows hundredths of a second rounded down. This keeps a measured 4.9999 seconds below the five-second line. For the late-opening diagnosis the service compares the original timestamps before rounding.

## How a game changes

During a scheduled opening, Kalshi moves the market from `initialized` to `active` when its published opening time arrives. The exchange sends an `activated` event when it reactivates a paused market or reopens one. Ordinary scheduled openings have no such event. See [Market lifecycle](https://docs.kalshi.com/getting_started/market_lifecycle), [List markets](https://docs.kalshi.com/api-reference/market/get-markets) and [Get one market](https://docs.kalshi.com/api-reference/market/get-market).

The [collector](../../src/kalshi_btc_lab/collectors/public_poller.py) looks for the upcoming round during the last three minutes of the current one. It keeps a candidate in memory. The exact market, its 15-minute window and its active status must match before the switch. The normal open list still runs. If it lags, the collector can use a direct check, or a narrow query for the scheduled close time when the next ticker is missing. A scheduled opening alone cannot substitute for an active market or a fresh price.

The [WebSocket reader](../../src/kalshi_btc_lab/collectors/ws_adapter.py) needs a new snapshot for the new market. It applies subsequent price changes in order. After about 2.5 seconds without a fresh update for an active game, the reader can [request a new snapshot](https://docs.kalshi.com/websockets/orderbook-updates) on the same subscription. After about 3.5 seconds of silence it can reconnect. A stalled network can still produce a five-second gap.

If the exchange reports a pause, Practice stops using that market and discards the old book. A list that still shows the game as active cannot restore it. When the exchange confirms that the game has resumed, the collector requests a fresh book. Late messages from the pause are kept as evidence. If a direct response contradicts the scheduled market identity, an already active local record can move to `unconfirmed`. This local status supplies no settlement result.

When the exchange sends a rate limit, the collector delays REST requests for a shared interval of one to 60 seconds, including checks for the next game. The streaming connection can keep delivering updates. A long rate limit can still affect coverage. If a restart interrupts the normal 20-second wait before sealing a closed game’s files, the periodic maintenance pass also looks for closed, observed games at least two minutes old.

A background task also archives each market after it closes. Its trades normally leave the working database one pass later, about five minutes. They stay longer if any of them changed, or if the archive with all of them is not in its final place. While finalizing an archive, the collector identifies each verified trade using its unique ID and checks the ticker before removing the verified working copy. This shortens the database lock that incoming quotes and trades can otherwise wait on. Archive confirmation, pruning and receipt bookkeeping remain one transaction. The receipts of archived trades normally go 12 hours later in small steps, and incoming quotes and trades are saved between them. They go in one step if the archive is not in its final place or another program saves at the same time. The original raw price tape and paper trading history stay intact.

## Test your own instance

1. Start with [Run your own copy](launch.md) and a read-only Kalshi key. The offline rehearsal has no real prices.
2. Record the exact Git revision, instance time zone, release time and source of quotes. Compare the first full hour after a release with like-for-like time slots under the previous release. Note service restarts separately.
3. Look up the same UTC opening across the market calendar, collector events, archived first book and reader reports. Use a consistent UTC clock. Convert dashboard times before comparing them. Report unmeasured times as unknown.
4. Count scheduled rounds, rounds with late first books, other failures and clean rounds. Keep the number of missing records visible. For comparisons, use equal windows and examine the top of the hour separately from :15, :30 and :45. A single fast change does not establish a day-long improvement.
5. For a useful failure report, give the owner the opening time, each reader's evidence, relevant collector events, revision and the number of affected rounds. Use aggregate timing and counts. Keep order books, account records, credentials and personal details out of the report.

Use [maintenance checks](maintenance.md) to run synthetic tests before releasing a change. A healthy service may still be waiting for prices. A per-round failure is valuable evidence even when the process stays healthy.
