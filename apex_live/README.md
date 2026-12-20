# Apex Live · Real money

Run one to four Bitcoin 15-minute recipes on a single primary Kalshi account. Each slot has its own cash, size, profit, fees, controls and history. Practice results are simulations and never activate a slot. The practice dashboard and its 37 accounts have no access to this app's key or orders.

## Open the desk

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
- Pick a recipe in a stopped slot. The selector shows practice names, net results, win rates and trading days. Check the simulated starting balance, date and number of trades. The live result for this recipe in this slot is separate from the slot totals, which include past recipes.
- Choose a budget and **1–100 whole contracts per purchase**. Selecting a recipe suggests its practice size. For example, a $25 slot cannot buy 100 contracts at 92¢. The estimated purchase assumes the usual price band. Actual fills and fees vary. The original full-size signal is still required for a smaller order.
- **Start real trading** activates that slot immediately. Repeat for up to four slots. Allocations are bookkeeping on the same account. They do not isolate exchange funds or restrict the key. Combined assigned cash must be available. Avoid other orders in these markets. Each slot reuses its proceeds and can lose its entire allocation. There are no automatic refills.
- While stopped and flat, change recipe or size and **Resume** with the remaining cash. To change a budget, **Release remaining cash to reallocate**, then explicitly assign a new amount. This does not move money or erase past results. A switch never grants a second buy attempt for the same slot in a round.

## Why four slots do not guarantee a hedge

Every slot observes the same market. If two slots each buy ten Up contracts, Kalshi sees twenty. A sale by one slot can reduce only its own quantity. An opposing order could close another slot's trade, so the first filled purchase establishes the direction for that round. The desk displays conflicting signals and skips them. It never buys the opposite direction as a substitute for an exit. See [Kalshi's explanation](https://help.kalshi.com/en/articles/13823806-buying-yes-vs-selling-no).

All 37 practice accounts are shown. The artificial slowdown and half-depth tests are simulation only. The other 35 choices include comparison copies. They share the exact practice entry definitions, including later starts, lower prices, profit feasibility and full-size eligibility. Execution comparisons use real account checks, actual exchange latency and [immediate-or-cancel orders](https://docs.kalshi.com/api-reference/orders/create-order-v2). No simulated queue, fill or delay is imposed. Some choices therefore trade identically. All strategies recheck the latest price before sending. A purchase can miss or fill partly. Loss and time exits may be retried at changed prices, and losses can exceed the configured trigger. Hold-to-result recipes do not sell early.

## Stop and recovery

- Closing the page, signing out or disconnecting SSH does not stop trading. Running slots resume after a server restart. **Stop slot** and **Stop all trading** halt both new buys and automatic sales. A stop request may wait for an in-flight submission to return or time out. Submitted orders may still fill. Check [your portfolio](https://kalshi.com/portfolio).
- **Stop buying · Finish this trade** leaves the current exit rule in charge. **Manage this trade only** resumes that rule after a stop. A hold-to-result recipe still waits for settlement. If a slot stops for review, automatic sales also stop. Check recent activity for the reason. Stopped slots continue to reconcile orders and settlements.
- A pending order prevents another order for that market until verified, including other exits. Never resend it. **Check this order again** optionally takes a Kalshi order ID. A matching receipt is retained until all fills and fees agree. A missing receipt alone cannot clear an order. An unacknowledged exit can be retired after close only when all orders, fills, flat account and full remaining binary settlement prove it sold nothing. For an unacknowledged purchase, the market must be finalized with a binary outcome, every terminal order and fill must agree, the account must be flat and any remaining position must have an exact settlement. Only then can the missing purchase be retired without resending. A connection setup failure or an explicit rate-limit rejection stops that slot. Timeouts after sending and server errors require reconciliation. Contact Kalshi with the reference for unresolved orders.
- If you manually sold the **entire** position, stop all affected slots and choose **Verify full manual sale**. Full reconciliation credits remaining contracts proportionally in a single transaction. Partial or conflicting outside sales need investigation. Do not clear the ledger or start another copy.

## Astra lab preview

The [Astra Watch, Ask Astra and round comparison lab](tests/ASTRA.md) uses a separate simulated desk and mock replies. It does not run on the real-money desk. It cannot place orders, email alerts or spend OpenAI credits.

## Operation

Use a separate Compose project. The default root is `/srv/kalshi-btc-lab`. Keep `apex-live/private` and `apex-live/market` outside the checkout, owned by UID 1000 with mode 0700. Keep `connection.json` (0600) and `ledger.sqlite3` together. A funded ledger remains bound to the original key. Stop trading and revoke a compromised key at Kalshi. Reconcile before any key replacement.

The networkless reader tails recorded WebSocket data and reads collector SQLite and published practice summaries read-only. It publishes only market and comparison files. It has no private mount. The desk reads those files read-only. Stale data can delay both buys and sales. The reader can restart without altering any practice account. The desk uses one exclusive process lock, one writer, durable order IDs before sending, per-slot revisions, and one atomic transaction for multi-slot settlements and stops. The health check watches the order worker. If it exits unexpectedly the service restarts and checks any saved order before continuing. Persistent storage failures require operator attention and can delay exits.

Build the desk image once on the development VM. With the validated image loaded, set `APEX_IMAGE` to the pinned tag for both services. From the repository root use `docker compose -f apex_live/compose.yaml up -d --no-build reader desk`. Verify both health checks, loopback binding, advancing market data and stopped slots before use. Use the existing release lock on the server. Never run the synthetic preview against a production mount.

Legacy account row 1 and history are retained. Additional rows represent slots 2–4 and round configuration (0). Before upgrading, confirm a stopped desk with no unresolved order or position and preserve a protected backup. Roll back to the previous single-slot release only before any new trading or allocations, restoring its matching validated ledger and configuration if needed. After live activity, stop and reconcile first. Never replace a newer ledger with an old snapshot.

Run `PYTHONPATH=src python -m pytest tests apex_live/tests` with Node available. The optional synthetic UI smoke uses `python -m apex_live.tests.preview` and `node apex_live/tests/browser.cjs` with Playwright and a writable /out in an isolated network namespace. The fixture uses temporary state, a fixed test code, and no trading worker. Tests cannot verify funded exchange behavior.
