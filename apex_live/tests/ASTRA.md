# Astra simulation

This preview uses a disposable desk, sample prices and a made-up account. The normal launcher never enables the preview. There are no real orders, keys, emails, OpenAI requests or cloud connections. The browser test runs inside the desk's isolated network and publishes no port.

## Read the tile

1. Look at **Last round ended at** and **Last round after fees**. The sample desk ended with $98.42 after gaining $0.56. **This round started at** stays at $98.42 while the current picks are open.
2. **Free cash** is money the recipes can still spend. **At risk** is the purchase cost still exposed after any partial sales. Money reserved while a buy is unconfirmed is shown separately. A smaller cash balance during a trade does not tell you the result.
3. Open **Compare rounds**. Choose **All recipes**, a slot, or **Bitcoin**. Choose **Current round** or a previous closing time. Each row compares the selected round with the immediately preceding 15 minutes. Times are Pacific. A missing earlier round leaves a dash. The three numbers above the table always describe the latest rounds.
4. **Round gain / loss** includes fees. **Before fees** adds that round's fees back once. A pending result is blank until the desk can confirm it. A round with no trades has zero change. A changed allocation or recipe can make trading returns impossible to compare. The preview leaves those returns blank. It does not reconstruct old account balances from the last 60 activities.
5. Free cash, account cash, risk, open positions and quotes are snapshots from just before close, or the latest sample while open. Final balance, cumulative profit, win counts and finished trade counts include confirmed settlements. A change in a win rate uses percentage points. The demo keeps $25 outside the recipes. That money is included in the account cash row only.
6. In **Ask Astra**, try “What happened last round?”, “And slot 2?”, “What does slot 1 need to win?” and “How much cash is free?” The lab uses a local pattern matcher. It simulates an API response containing only a topic and a slot. Local code supplies the numbers and explanations. This tests the interface and fallback behavior, not the quality of a real AI model. Clear chat to erase the displayed conversation and follow-up context. Do not enter private details.

## What Watch checks

The demo publishes a limited summary once per second. A separate process checks it even when chat or the browser is closed. It watches all four slots. A slot that stopped by itself, a slot whose cash can't buy its size, a missing slot, a failed worker, an order unresolved for 60 seconds or a position still unsettled five minutes after close raises a warning. A stop, a pause or a limit change by the owner does not. A changed limit is one line in the past alerts. Bitcoin and contract prices have separate freshness limits. Missing prices for a minute raise an alert. A desk update older than 15 seconds or Watch report older than 12 seconds suppresses current amounts.

The browser checks every four seconds while visible. The local report remembers the last 30 changes across Watch restarts and displays up to eight. Realized gains, losses and drops from a positive peak use $10 steps. A new peak resets the drop warning. No alerts leave the lab.

The fixture starts with two recipes, five prior rounds including a skipped round, and one current round. It rolls into empty rounds after the sample settles. Restarting the fixture resets sample positions and history. Start a new isolated directory for a completely new run.

## Reproduce on the isolated lab host

Use an approved, source-only checkout on the lab VM. The commands below start in the repository root under a unique test directory. Use a fresh directory on each run, UID 1000 and a local Playwright image with Chromium and WebKit installed. Leave production Compose, mounts and environment files out of the lab.

```bash
set -eu
name="astra-$(date -u +%Y%m%d%H%M%S)-$$"
export ASTRA_IMAGE="$name:simulation"
export ASTRA_LAB="$PWD/$name-sandbox"
mkdir -m 700 "$ASTRA_LAB"
mkdir "$ASTRA_LAB"/{in,watch,ask,scenarios,out}
docker build -f apex_live/Dockerfile -t "$ASTRA_IMAGE" .
dc() { docker compose -p "$name" -f apex_live/tests/compose.astra.yaml "$@"; }
trap 'dc down --timeout 3' EXIT
dc up -d --no-build --pull never desk ask watch
pw=claude-pw-php:1.62.0
browser() {
    echo "$1" > "$ASTRA_LAB/scenarios/desk"
    : > "$ASTRA_LAB/scenarios/chat"
    dc restart desk
    sleep 4
    docker run --rm --shm-size=512m --network "container:$(dc ps -q desk)" \
      -v "$ASTRA_LAB/out:/out" -v "$ASTRA_LAB/scenarios:/scenarios" \
      -v "$PWD/apex_live/tests:/check:ro" "$pw" node /check/astra.cjs "$2"
}
browser '' ''
browser '' --webkit
browser buy-pending --buy-pending
browser rollover --rollover
dc down --timeout 3
trap - EXIT
```

The one-use lab sign-in expires after five minutes. Restart the disposable desk for each browser run. The test supplies the fixed fixture code. No login for any real account is required. The **rollover** run starts about a minute before close and verifies the two sample winners add $0.93 together. **buy-pending** starts with an unconfirmed purchase. The regular Chromium run also covers an unconfirmed sale, paused chat credits, an unavailable model, stale and restored data, a disconnected monitor and an expired browser session.

For manual fault tests, put one word in the simulation's `scenarios/desk` file. Use `worker`, `pending`, `stopped`, `short`, `quotes`, `stale` or `pause` to change the Watch input. Use `expired`, `exhausted`, `unknown` or `unavailable` in `scenarios/chat`. Empty each file to recover. These controls inject test conditions into the monitor or chat only. The underlying fixture can still show its original positions. No trial enables an external API or verifies an actual billing allowance.

The regular Python regression command in the parent README includes the synthetic watch, chat and accounting tests. Keep the browser and fault checks separate from production. A future live integration needs a verified source of before-close and confirmed balances, durable history, separate deployment review and explicit authorization for live data, API spending or notification delivery.
