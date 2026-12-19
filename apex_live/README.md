# Apex Live · Real money

A separate app runs one recipe, **Quiet market · Original** (Quiet Theta). It can place real orders on the primary Kalshi account. The recipe looks at the same rounds as the [practice dashboard](../README.md). Results there are simulations. A live order can miss, fill partly or lose the full amount spent.

## First use

1. On the Windows computer with SSH access to the app server, double-click **Open Apex Live.cmd**. Keep that window open. It shows a one-time code that works for five minutes. Open [the private dashboard](http://127.0.0.1:14516) and enter the code. Anyone setting this up on another machine must configure their own SSH host alias and server path first.
2. Use [Kalshi Transfers](https://kalshi.com/account/banking) to fund the primary account if necessary. The app can never initiate a bank transfer or withdrawal.
3. In [Kalshi Profile settings](https://kalshi.com/account/profile), create a separate API key with read and trading access. Keep the practice app's read-only key separate. Select the new key file and enter its ID only on the private dashboard. The signed requests use the [Kalshi authentication process](https://docs.kalshi.com/getting_started/api_keys). The app stores the key without encryption on disk in an owner-only directory so it can continue while the browser is closed. Only use a server you trust. Never commit, paste into chat or email a private key.
4. Click **Connect and check balance**. Check the account and prices before clicking **Use $100 and start real trading**. That action allocates $100 of available cash internally. It does not reserve a separate balance at the exchange. Avoid other trades or orders in the same rounds. The key can access more money than the app allocates.
5. Check **Recent activity** and [your Kalshi portfolio](https://kalshi.com/portfolio). Closing the page, signing out or disconnecting the tunnel leaves the service running. An already started recipe resumes after a server restart. **Stop all new orders** prevents buys and sales. It cannot cancel a request already sent. A remaining position can settle or be managed directly on Kalshi. Resuming uses the remaining cash.

## What one trade does

In minutes 3–14 the recipe looks for a calm market and tries to buy 100 contracts once in that round. It rechecks the original rules against the current order book. It can spend almost all $100 in one purchase. It reuses proceeds, with no automatic top-ups. A loss may leave too little money for another purchase.

It tries to sell at a 3% net gain, a 20% net loss, after five minutes or when 15 seconds remain. Losses can exceed 20%. [Kalshi V2 limit orders](https://docs.kalshi.com/api-reference/orders/create-order-v2) take what is available immediately and cancel the rest. Sells can only reduce the open position. Live timing and prices differ from the practice simulator. An unfilled buy uses up the attempt for that round.

## Interruptions and open positions

- **Stop all new orders** stops both purchases and automatic sales. A submitted order may still fill. The desk keeps checking orders and settlements even when stopped.
- With a trade or an order in progress, **Stop buying after this order** lets the desk manage only that trade. It stops when the trade ends or the purchase fills nothing. After a full stop, **Resume automatic sales for this trade only** can manage an existing position without restarting purchases. A missing or stale price delays orders until a fresh price arrives. A position can still lose money while prices are unavailable.
- After a lost reply, use **Check this order again**. If the receipt is missing you may supply Kalshi's order ID. The server checks the original client reference, market, direction, quantity, final status and applicable fills. A missing or conflicting result stays unresolved. The server never resends an uncertain order or clears it just because time passed. If necessary, contact Kalshi with the reference shown on screen.
- If you sold the entire remaining position yourself, stop all orders and use **Verify my manual sale**. The desk checks the market's fills against recorded purchases and sales, verifies no remaining position or resting orders and records the confirmed proceeds and fees. A mismatch or incomplete sale needs review. Verification sends no orders and leaves trading stopped.

## Operator notes

- This is a separate Compose project. From the repository root, create `/srv/kalshi-btc-lab/apex-live/private` with owner 1000 and mode 0700. The practice service must publish `data/quiet/prices/quote.json` first. With a validated `apex-live:1` image installed, run `docker compose -f apex_live/compose.yaml up -d --no-build desk`. Do not add a proxy or publish the port beyond loopback. Keep the private directory outside the checkout and out of the practice app.
- The app can read the published price file only. It has a separate account connection and ledger. One process owns the ledger. The server records a unique order ID before sending, checks final orders and fills, and credits verified settlement proceeds. A missing reply blocks new orders while the app looks for that exact ID. Do not resend, reset the ledger or start another copy to bypass a pending order. Compare against Kalshi and resolve any discrepancy first.
- Account and order state live in `ledger.sqlite3`. Credentials live in `connection.json` with mode 0600. Retain both together on upgrades. If a key is compromised, stop trading and revoke it at Kalshi. A funded ledger is bound to the original key. Key replacement requires an operator to reconcile that account before changing the binding.
- To roll back the service, stop new orders, reconcile pending orders and any open position first, then stop only the `desk` service. Preserve the ledger. Stopping the practice price reader also prevents the live app from sending new orders, including exits.
- Tests use a simulated exchange without account access. Real trading and bank transfers are never part of deployment verification.
