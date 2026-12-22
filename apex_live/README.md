# Apex Live · Real money

Run one to four Bitcoin 15-minute recipes on a single primary Kalshi account. Each slot has its own cash, size, profit, fees, controls and history. Practice results are simulations and never activate a slot. The practice dashboard and its 57 accounts have no access to this app's key or orders.

## Open Apex Live through Cloudflare

Use https://aplive.8westit.com with your separate Apex Live username and password. This opens the same real-money controls and account as the private desk. Anyone with this password can trade. Use a unique password. There is no second factor. Kalshi key setup stays on the private launcher.

Provision or rotate credentials with `ssh -t btc-bets docker exec -it apex-live-desk-1 python -m apex_live.public_login`. Enter the username and password at the prompts. The private directory holds only a hash alongside the username for this login. Without this file no public login succeeds. Rotation invalidates previous public sessions. Sessions expire after 12 hours or on logout or restart. Six login attempts per minute are allowed across the single account.

On the connector running on btc-bets, publish only aplive.8westit.com to HTTP `127.0.0.1:14517`. Preserve Host and Cloudflare's X-Forwarded-Proto. Use HTTPS at the edge, bypass caching and keep port 14516 private. Confirm anonymous requests redirect to sign-in, HTTP cannot serve the form, and the signed-in dashboard works without submitting trades. Removing the route stops external access.

Deploy only the desk with the existing lock, verified backup, stopped slots and no outstanding positions or pending orders. Keep the old image and Compose manifest for rollback. Recreate only the desk with the previous manifest and image if necessary after checking the ledger again. Never restore an older ledger as part of an application rollback.

## Open the private desk

1. On your Windows computer double-click **Open Apex Live.cmd**. Leave the window open. Go to [the private dashboard](http://127.0.0.1:14516) and enter the code within five minutes. The launcher needs SSH access to the configured server. Never publish this port or forward it through a public proxy.
2. Watch **Kalshi · Bitcoin 15m** or click **Pop out**. The chart uses the collector's recorded BRTI ticks. The line to beat, 60-second average, countdown and Up and Down asks are for reference only. Missing data leaves gaps. A restart partway through a round or missing the opening five seconds can delay entries until the next full round. The chart can be available while the trading feed waits for a fresh, complete signal.
3. If already connected, click **Check balance**. Otherwise create a separate API key with read and trading permissions in [Kalshi profile settings](https://kalshi.com/account/profile). Use the key ID and the file containing only the complete private key block. Keep the practice key separate. The server saves this trading key unencrypted in a private folder so the desk can run when your PC is off. Never send keys in chat, save them in the checkout or include them in a build.
4. Use [Kalshi Transfers](https://kalshi.com/account/banking) if you choose to fund the account. Apex Live cannot initiate a bank transfer, withdrawal or deposit. A connected account alone does not start trading.

## What did each recipe pick?

Look under **Your recipes** in the Bitcoin tile or its pop-out. Each funded slot also shows its pick on the recipe card. Times are Pacific. The chart checks prices every second, and the desk refreshes positions every five seconds while visible.

- **No open trade** means the recipe holds no contracts. A previous trade, when available in recent activity, is labeled **Last trade** with its result after fees.
- **Waiting for Kalshi** means the desk has sent a request. It may fill completely, partly, or not at all. Wait for confirmation. A pending sale shows the last confirmed count until the receipt arrives.
- **Up (YES)** or **Down (NO)** shows the contracts still held. **Order sent** is when the desk placed the request. **Confirmed** is when Apex recorded the purchase. The average price is per contract. The total paid includes fees for the original purchase, even if some contracts have since sold.
- **To win at the end** explains which side of this round’s target the final one-minute average needs to land on. For example, with an “at least $97,000” rule, Up wins at $97,000 or above, and Down wins below $97,000. A price during the round can change before the close. A recipe can also sell early, so check the finished result for the actual profit or loss. See [Kalshi’s 15-minute rules](https://assets.kalshi.com/contract_terms/CRYPTO15M.pdf).
- If the market or its target changes, Apex checks the market ID and closing time before displaying a winning condition. During a connection problem, check Kalshi directly. The pop-out has no trading controls. Keep it private because it shows your positions.

## Set up slots

- **Change round limit** optionally sets a combined dollar ceiling for all purchases in one market. It counts buys with fees, including purchases already sold. New buys allow a cent plus up to one more cent for per-fill rounding at the worst order price. A confirmed debit beyond the estimate stays with its slot, including any negative cash, so the desk can still track and sell the position. Lowering a limit cannot undo a purchase. Blank means no extra ceiling beyond available slot cash. The limit never restricts an exit.
- Pick a recipe in a stopped slot. The selector uses the same names and headings as Apex Odds Paper, with each practice account's net result, win rate and trading days. Check the simulated starting balance, date and number of trades. The live result for this recipe in this slot is separate from the slot totals, which include past recipes.
- Choose a budget and **1–100 whole contracts per purchase**. Selecting a recipe suggests its practice size. For example, a $25 slot cannot buy 100 contracts at 92¢. The estimated purchase assumes the usual price band. Actual fills and fees vary. The original full-size signal is still required for a smaller order. [Five-minute recipes](#five-minute-recipes) are sized by a share of the slot's cash instead.
- **Start real trading** activates that slot immediately. Repeat for up to four slots. Allocations are bookkeeping on the same account. They do not isolate exchange funds or restrict the key. Combined assigned cash must be available. Avoid other orders in these markets. Each slot reuses its proceeds and can lose its entire allocation. There are no automatic refills.
- While stopped and flat, change recipe or size and **Resume** with the remaining cash. To change a budget, **Release remaining cash to reallocate**, then explicitly assign a new amount. This does not move money or erase past results. A switch never grants a second buy attempt for the same slot in a round.

## Why four slots do not guarantee a hedge

Every slot observes the same market. If two slots each buy ten Up contracts, Kalshi sees twenty. A sale by one slot can reduce only its own quantity. An opposing order could close another slot's trade, so the first filled purchase establishes the direction for that round. The desk displays conflicting signals and skips them. It never buys the opposite direction as a substitute for an exit. See [Kalshi's explanation](https://help.kalshi.com/en/articles/13823806-buying-yes-vs-selling-no).

All 57 practice accounts are shown. The artificial slowdown and half-depth tests are simulation only. The other 55 can trade: the 20 [five-minute recipes](#five-minute-recipes) and 35 others, which include comparison copies. Those 35 share the exact practice entry definitions, including later starts, lower prices, profit feasibility and full-size eligibility. Execution comparisons use real account checks, actual exchange latency and [immediate-or-cancel orders](https://docs.kalshi.com/api-reference/orders/create-order-v2). No simulated queue, fill or delay is imposed. Some choices therefore trade identically. All strategies recheck the latest price before sending. A purchase can miss or fill partly. Loss and time exits may be retried at changed prices, and losses can exceed the configured trigger. Hold-to-result recipes do not sell early.

## Five-minute recipes

**Five-minute favorites** follow Paper's rule. They look once per round, with five minutes left. If the newest Bitcoin price known at that moment is at least $150, $200, $250 or $300 away from the price to beat, they buy the side that is ahead and hold it to the result. There is no early sale and no loss limit, so a wrong pick loses the whole purchase.

- **Size.** The recipe's 5, 10, 25, 50 or 100% is a share of the slot's free cash at that moment, fees included. **Most contracts per buy** is an extra limit, up to 100. The order uses the lowest price that buys the most whole contracts within that budget.
- **Time.** The order must leave within five seconds of the five-minute mark. Otherwise the round is skipped, never bought late. The desk checks the account and places one order at a time, so with several five-minute slots a later one can run out of time.
- **Reasons.** The slot says why it skipped: Bitcoin was too close to the price to beat, there was no fresh Bitcoin price, the price to beat was not known in time, the moment passed, or the cash was too little for one contract. A slot started after the five-minute mark waits for the next round.
- **How this differs from Paper.** Paper fills from the recorded offers a quarter second after the mark, with no 100-contract limit. Live sends a real order after checking the account, usually later, against whatever is still for sale. It can fill at another price, partly or not at all. Paper starts every account at $100.
- **Other slots.** The one-direction rule and the round limit apply here too. A 100% recipe can spend all of a slot's cash on one round.

The reader decides the side from the collector's saved Bitcoin prices, with the same code as Paper's five-minute worker. It needs `data/favorites/report` mounted read-only at `/input/favorites` for the practice results in the selector.

An older image does not know these recipes. Its desk refuses a ledger whose slot uses one, and its page cannot show their activity. Roll back only before the first five-minute recipe has been started. After that, fix forward.

## Stop and recovery

- Closing the page, signing out or disconnecting SSH does not stop trading. Running slots resume after a server restart. **Stop slot** and **Stop all trading** halt both new buys and automatic sales. A stop request may wait for an in-flight submission to return or time out. Submitted orders may still fill. Check [your portfolio](https://kalshi.com/portfolio).
- **Stop buying · Finish this trade** leaves the current exit rule in charge. **Manage this trade only** resumes that rule after a stop. A hold-to-result recipe still waits for settlement. If a slot stops for review, automatic sales also stop. Check recent activity for the reason. Stopped slots continue to reconcile orders and settlements.
- A pending order prevents another order for that market until verified, including other exits. Never resend it. **Check this order again** optionally takes a Kalshi order ID. A matching receipt is retained until all fills and fees agree. A missing receipt alone cannot clear an order. An unacknowledged exit can be retired after close only when all orders, fills, flat account and full remaining binary settlement prove it sold nothing. For an unacknowledged purchase, the market must be finalized with a binary outcome, every terminal order and fill must agree, the account must be flat and any remaining position must have an exact settlement. Only then can the missing purchase be retired without resending. A connection setup failure or an explicit rate-limit rejection stops that slot. Timeouts after sending and server errors require reconciliation. Contact Kalshi with the reference for unresolved orders.
- If you manually sold the **entire** position, stop all affected slots and choose **Verify full manual sale**. Full reconciliation credits remaining contracts proportionally in a single transaction. Partial or conflicting outside sales need investigation. Do not clear the ledger or start another copy.

## Astra Watch and local questions

After signing in, find **Astra Watch** below the Bitcoin chart. The first three amounts are the previous ending balance, previous result after fees and current opening balance for the recipes. Free cash falls when a trade opens. Only a finished trade changes closed profit.

Open **Compare rounds** to compare all recipes, one slot or Bitcoin with the preceding 15 minutes. Select a closing time to look back. The table keeps the latest 673 observed closes plus the active round. It does not backfill missing rounds. Cash, risk and prices use observed samples. Account cash is the last checked exchange balance when available. Watch never refreshes the account itself. An unknown opening, pending settlement, changing allocations or overlapping orders can leave a dash. If a result is still unconfirmed an hour after close, Watch marks that comparison unavailable. The desk keeps checking the order. A no-trade round can show zero change when both balances are known. Never use an old quote as the final settlement.

Try **Ask Astra** with “What did my recipes pick?”, “What about slot 2?”, “How much did fees cost?” or “What happened last round?” Answers use local rules and the latest report. No questions leave the desk and there are no API charges. Chat cannot place orders, stop a slot or change settings. Watch keeps checking when the page closes. It shows alerts here when the page reopens. Email and push delivery are off. A seven-day reminder does not stop trading.

Watch checks the configured slots and purchase limit, worker health, stale prices, stalled orders and late settlements. It records changes and $10 milestones based on closed results. If numbers disappear, check the desk status and confirm open orders with Kalshi. The [separate simulation](tests/ASTRA.md) uses fake data and never runs on the real-money desk.

## Operation

Use a separate Compose project. The default root is `/srv/kalshi-btc-lab`. Keep `apex-live/private` and `apex-live/market` outside the checkout, owned by UID 1000 with mode 0700. Keep `connection.json` (0600) and `ledger.sqlite3` together. A funded ledger remains bound to the original key. Stop trading and revoke a compromised key at Kalshi. Reconcile before any key replacement.

The networkless reader tails recorded WebSocket data and reads collector SQLite and published practice summaries read-only. It publishes only market and comparison files. It has no private mount. The desk reads those files read-only. Stale data can delay both buys and sales. The reader can restart without altering any practice account. The desk uses one exclusive process lock, one writer, durable order IDs before sending, per-slot revisions, and one atomic transaction for multi-slot settlements and stops. The health check watches the order worker. If it exits unexpectedly the service restarts and checks any saved order before continuing. Persistent storage failures require operator attention and can delay exits.

Use the existing server release lock and a verified backup with every slot stopped and no pending orders or positions. Build the image once on the development VM. Under the existing root create `apex-live/astra/{config,in,watch,ask}` as separate private directories owned by UID 1000, mode 0700. In `config/watch.json` set `started` to the experiment start in Unix seconds, `slots` to the watched slot numbers and `cap` to the expected positive dollar limit as a decimal string. Use 0600 permissions. These are monitoring expectations only. To change them, update the private config and restart the monitor and desk during the next safe stopped window. No key belongs in this file.

With the validated image loaded, pin `APEX_IMAGE` to the same tag for all services. Run `docker compose -f apex_live/compose.yaml up -d --no-build reader desk watch ask` from the repository root. Verify all health checks, private sign-in, loopback binding, advancing market data, current Watch timestamp, local chat and unchanged stopped slots. Neither helper has an exchange client, network connection, ledger, connection file or published port. Only the desk writes the monitor input, only Watch writes reports and only Ask writes its socket. Keep these private directories outside the checkout. Never mount production state in a preview. For runtime rollback, stop the new helpers and recreate the prior desk and reader with the previous Compose file and verified image after rechecking the stopped ledger. Preserve the current ledger.

Legacy account row 1 and history are retained. Additional rows represent slots 2–4 and round configuration (0). Before upgrading, confirm a stopped desk with no unresolved order or position and preserve a protected backup. Roll back to the previous single-slot release only before any new trading or allocations, restoring its matching validated ledger and configuration if needed. After live activity, stop and reconcile first. Never replace a newer ledger with an old snapshot.

Run `PYTHONPATH=src python -m pytest tests apex_live/tests` with Node available. The optional synthetic UI smoke uses `python -m apex_live.tests.preview` and `node apex_live/tests/browser.cjs` with Playwright and a writable /out in an isolated network namespace. The fixture uses temporary state, a fixed test code, and no trading worker. Tests cannot verify funded exchange behavior.
