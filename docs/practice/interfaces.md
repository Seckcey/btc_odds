# Settings, commands and API

[Handbook](README.md) · [Run your own copy](launch.md) · [Running a copy](operations.md) · [Use it from a script](script.md)

These contracts belong to Practice. Two programs answer browsers. **`site`** serves the five Paper pages. The **recorder** (`collector`) keeps the old pages until they are deleted. [What moved where](#the-paper-site) lists every address. The [CLI](../../src/kalshi_btc_lab/cli.py), [configuration parser](../../src/kalshi_btc_lab/config.py), [dashboard routes](../../src/kalshi_btc_lab/web.py) and [owner routes](../../src/kalshi_btc_lab/analysts/routes.py) are the authoritative interfaces at the checked-out revision.

To read results or start a test from a script, use [the script page](script.md). This page is the full reference behind it.

## Three places for configuration

1. [Root Compose](../../compose.yaml) expands the shell variables below on the **host**. The [public manifest](../../deploy/proxmox-vm/compose.public.yaml) uses fixed server paths and a reverse proxy. They are different installations.
2. The collector's `env_file` populates its **container**. [The example](../../.env.example) intentionally has blank credentials. `LabConfig.from_env` reads the process environment. Running Python directly does not automatically read that file.
3. Only the optional analyst service mounts its own [private settings and key files](analysts.md#provisioning-a-separate-instance). The other workers have fixed mounts. No hosted key belongs in the collector environment.

### Host interpolation

| Name | Root manifest default | Meaning |
|---|---|---|
| `KALSHI_DATA_ROOT` | `./var/data` | Persistent bind root. Must be unique per instance. |
| `KALSHI_RESEARCH_ROOT` | `./research` | Read-only historical package root. Use an empty directory for a new study. |
| `KALSHI_ENV_FILE` | `./.env` | Optional collector environment file. An absent file does not satisfy sign-in requirements. |
| `KALSHI_BIND_ADDR` | `127.0.0.1:14415` | Host address and port of the recorder's old pages. |
| `KALSHI_SITE_BIND_ADDR` | `127.0.0.1:14416` | Host address and port for the Paper site. |
| `KALSHI_ANALYST_SETUP` | `/srv/kalshi-btc-lab/analyst-setup` | Private worker setup directory. Always override on an independent instance. |

A copy from the install guide sets all of these in its `shell.sh`, with `RUN`, `PROJECT` and `PAPER_IMAGE` for its own helper. No setting can change the market or make Paper trade.

### Collector process

| Name | Default or required value | Interpretation |
|---|---|---|
| `EXECUTION_MODE` | `paper_readonly` | Only accepted execution mode |
| `KALSHI_SERIES_TICKER` | `KXBTC15M` | Only accepted collector series |
| `DISPLAY_TIMEZONE` | `America/Los_Angeles` | Valid timezone name. Records use UTC. The analyst calendar remains Pacific. |
| `KALSHI_API_BASE` | `https://external-api.kalshi.com/trade-api/v2` | HTTPS on the allowed REST host or `api.elections.kalshi.com` |
| `KALSHI_WS_URL` | `wss://external-api-ws.kalshi.com/trade-api/ws/v2` | WSS on the allowed socket host or `api.elections.kalshi.com` |
| `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH` | Empty | Dedicated read-only feed identity and path **inside** the process. Both are needed for the authenticated feed. |
| `KALSHI_SUBSCRIPTIONS_ENABLE_BRTI` | `true` | Requests the index stream when configured |
| `POLL_INTERVAL_SECONDS` | `2.0` | REST poll cadence, 0.5–60 seconds |
| `HTTP_TIMEOUT_SECONDS` | `8.0` | HTTP timeout, 0.2–30 seconds |
| `STALE_AFTER_SECONDS` | `5.0` | General stale threshold, 0.5–60 seconds. Individual research filters can be stricter. |
| `ORDERBOOK_DEPTH` | `0` | Integer 0–100. Zero leaves the depth request unrestricted by this setting. |
| `SETTLED_REFRESH_SECONDS` | `60.0` | Refresh settled market information |
| `PARQUET_REFRESH_SECONDS` | `300.0` | Refresh analytical exports |
| `DATA_DIR` | `var/data` | In Compose use `/data` to match the persistent mounts. |
| `RESEARCH_DIR` | `research/kalshi_research` if present | Historical import source. In Compose set `/data/research/kalshi_research`. An absent directory skips import. |
| `HTTP_HOST`, `HTTP_PORT` | `127.0.0.1`, `8000` | For root Compose use `0.0.0.0` **inside the container** and a loopback binding on the host. |
| `DEFAULT_AUDIT_CONTRACTS` | `100` | Decimal quantity for the entry friction illustration |
| `BALANCE_PRECISION` | `0.0001` | Supports `0.0001` or `0.01`. Record the value with every replay. |
| `LOG_LEVEL` | `INFO` | Collector log verbosity |
| `AUTH_ENABLED` | `true` | With authentication on, missing owner settings stop startup. Turning this off removes login protection for the general dashboard and disables the analyst interface. |
| `DASHBOARD_USERNAME` | `admin` | Nonempty configured owner name |
| `DASHBOARD_PASSWORD_HASH` | Required when signed in | Generate with the password command. Quote the hash in the env file to preserve dollar signs. |
| `DASHBOARD_SESSION_SECRET` | Required when signed in | At least 32 characters. The generator returns 64 hex characters. |
| `COOKIE_SECURE` | `true` | Use true behind HTTPS. False only for isolated plain HTTP on loopback. |
| `SESSION_TTL_SECONDS` | `43200` | Twelve-hour session lifetime by default, minimum 60 seconds |
| `TRUSTED_PROXY_COUNT`, `TRUSTED_PROXY` | `0`, empty | Direct access ignores forwarded headers. For the server installer's Caddy use one trusted hop and `caddy`. For a proxy in front of a private copy, use [these values](operations.md#https-in-front-of-a-private-copy). |

Boolean true values are `1`, `true`, `yes` and `on`, ignoring case. Empty values use defaults. Other nonempty strings parse as false, so spell security flags explicitly and verify the resulting access boundary. Do not print an expanded Compose manifest, process environment or credentials into a ticket.

## Command line

Use Python 3.12 with [locked dependencies](../../requirements.lock.txt) and `PYTHONPATH=src` from the repo root, or the image with `/app/src` already present. Prefix each command below with `python -m kalshi_btc_lab.cli`. Except for the two credential generators and `ws-replay`, the commands first load the full collector configuration, including its authentication checks. Use the one-shot container examples below to avoid touching another database.

| Command | Side effects and output |
|---|---|
| `serve` | Creates folders, opens the main store, attempts import when a research package exists, starts the poller and optional WebSocket adapter, then serves the Waitress dashboard. One collector per data root. |
| `import-package [--force]` | Verifies and imports the historical package into a writable store and exports analytics. Force requests a re-import. Use a disposable copy. Missing package exits 2. |
| `collect-once` | Runs one public REST poll in a new collector session. Writes receipts and store state. An unusable book returns exit 2. Never run against another writer's root. |
| `friction-report [--contracts 100]` | Prints example all-in costs and the minimum grid bids for a 3% net target. No market feed needed. |
| `hash-password [--stdin]` | Generates a scrypt password hash. Interactive mode asks twice with input hidden. Minimum 12 characters. Treat the hash as sensitive. |
| `generate-secret` | Generates a session secret. Redirect it straight to restricted configuration. |
| `site` | Serves the Paper pages. Opens its own sign-in database under `DATA_DIR/site` and reads published reports. Exits if the settings contain a Kalshi key. |
| `run-replay` | Recomputes recorded Level 2 results using the main store and raw folder. Writes analytical caches. |
| `walk-forward-study` | Recomputes the historical chronological calibration, validation and holdout study. Writes caches. |
| `ws-replay` | Reads a snapshot's market database and receipt-ordered WebSocket archive. Writes JSON to stdout or an explicit separate output. This is an offline analysis path. |

`ws-replay` accepts `--data-dir`, `--since-utc` and `--until-utc` for market close timestamps, `--latency-ms` (250), `--depth-haircut` (1.0), `--eval-interval-ms` (250) and `--output`. Milliseconds are nonnegative whole numbers. The depth fraction is greater than zero and at most one. The lower bound cannot follow the upper. This command defaults to `DATA_DIR` or `var`, unlike the collector. It independently checks `EXECUTION_MODE`, `SERIES_TICKER` and `BALANCE_PRECISION`. Specify the root explicitly. The output must be a new, separate report path outside raw, state and parquet. Protect SQLite sidecars too. Inspect an exit code of 2 and the structured error before interpreting an empty result.

```bash
# step: friction
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=64m \
  -e AUTH_ENABLED=false "$PAPER_IMAGE" \
  python -m kalshi_btc_lab.cli friction-report --contracts 7 > "$RUN/friction.json"
)
```

This isolated command serves no pages. The next one replays recorded games. It needs a [backup](operations.md#backup-and-restore) with its recordings, unpacked into a folder of its own. Set `RESTORE` to that folder. An offline rehearsal has no recorded games. Test the execution math there with [the synthetic study](first-study.md).

```bash
# step: ws-replay
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
test -f "$RESTORE/data/state/kalshi_lab.sqlite3"
mkdir -p "$RUN/analysis"
test ! -e "$RUN/analysis/replay.json"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  -v "$RESTORE/data:/snapshot:ro" -v "$RUN/analysis:/output" "$PAPER_IMAGE" \
  python -m kalshi_btc_lab.cli ws-replay --data-dir /snapshot \
  --latency-ms 250 --depth-haircut 1.0 --eval-interval-ms 250 --output /output/replay.json
)
```

The worker entry points run as Python modules under `kalshi_btc_lab`. Compose supplies the required paths. The suffixes are `start_reader quiet_worker`, `start_reader quiet_trial_worker`, `start_reader lab_worker`, `start_reader recipe_tests.worker`, `maker_worker`, `feed_quality`, `favorites.worker`, `value.worker`, `price_history.worker` and `analysts.worker`. [`start_reader`](../../src/kalshi_btc_lab/start_reader.py) runs the named worker unchanged and asks the recorder's database again when SQLite wrongly calls it read-only. Without it, the first three end at that error, and a recipe test doesn't count the game. `price_history.worker` asks again by itself. `python -m kalshi_btc_lab.price_history.show` prints a saved game and only reads. [Its options and files](price-history.md). The `discovery` service runs `feed_quality`. This starts a background reporter for `report/rounds.json` and calls the same `discovery.worker.run()` for research. Running the old entry point alone produces no new coverage report. Do not run a second module on an occupied ledger. The server-specific wrapper commands are described in the [VM guide](../../deploy/proxmox-vm/README.md).

## The Paper site

The [site](../../src/kalshi_btc_lab/site/app.py) has its own sign-in database and session secret. It uses the same username and password hash, the same lockout and the same protections as the recorder's pages. Every page and API needs the owner's session except `/login`, `/healthz` and the site's own style, script, font and icon files. Pages answer 302 to sign-in and APIs answer 401.

| Method and address | What it does |
|---|---|
| GET `/`, `/tests/new`, `/tests/<id>` | My tests, the new test form (`?from=<id>` copies a test, `?recipe=<key>` picks a recipe) and one test (`?page=2` for older games) |
| GET `/compare`, `/compare/recipes/<key>` | The four ranked recipes. `period` is `day`, `week` or `all`. |
| GET `/compare/everything` | All 33 practice accounts in one list. `sort` is `name`, `return`, `net`, `day`, `week`, `trades`, `won`, `drop` or `fee`. `back=1` flips the order. |
| GET `/compare/fair` | Fair tests. `run` picks a saved one, `period` the window and `detail` a recipe. |
| GET `/compare/favorites`, `/compare/favorites/<forward\|history>/<key>` | Five-minute favorites. `games=old` shows the recorded games. |
| GET `/compare/value`, `/compare/value/<key>` | Cheap leaders, and one of them with its games |
| GET `/compare/wait`, `/games`, `/games/<ticker>`, `/research`, `/settings`, `/round` | The other pages |
| GET `/api/game?since=<ms>&test=<id>` | The current game, prices newer than `since`, and what tests bought. Prices older than 5 seconds are left out. |
| POST `/api/tests/preview` | Checks a setup and returns the cost, win and loss. Saves nothing. |
| POST `/api/tests` | Starts a test. Returns 202 with its address. |
| POST `/api/tests/<id>/stop` | Stops it after the current game. Returns 202 with the end time. |
| POST `/look` | Saves light or dark in a cookie |
| GET `/healthz` | `{"ok":true}` when the website and its sign-in database work. It says nothing about the recorder. |

A test request holds `id` (24 lowercase hex characters you choose, so sending it twice makes one test), `slots`, `cap` and `days`:

```json
{
  "id": "0123456789abcdef01234567",
  "slots": [{"key": "settle", "cash": "100.00", "size": 5}],
  "cap": "6.00",
  "days": 7
}
```

Use one to four slots, whole sizes from 1 to 100, and 1, 7 or 30 days. `cap` may be `null`. Starting and stopping need the `X-Practice-CSRF` header with the token from the signed-in page. A 400 names the wrong `field`. A 409 means three tests are running or the test service is offline. A 503 means it could not be saved, so check My tests before you try again.

### Where each old address went

| Old address in the recorder | On the new site |
|---|---|
| `/`, with `#today` to `#settings` | `/`. The page reads the part after `#` and [opens the new page](dashboard.md#where-the-old-pages-went). |
| `/round` | Same address, new design |
| `/login`, `/logout`, `/healthz` | Same. `/healthz` reports only the website. |
| `/api/practice`, `/api/practice/comparisons`, `/api/practice/maker` | Same |
| `/api/practice/lab/…` and `POST /api/practice/lab` | Same |
| `/api/practice/research`, `/api/practice/research/rounds` | Same |
| `/api/practice/favorites/…`, `/api/practice/value/…` | Same |
| `/api/practice/analysts/…` | Same |
| `/api/current-round` | `/api/game` |
| `/api/status` | `/settings`, System check. Raw fields stay in the recorder. |
| `/api/coverage-audit`, `/api/observations`, `/api/replay-summary`, `/api/walk-forward` | Recorder only. No page uses them. |

## Authentication and HTTP reads

This section describes the recorder's own pages. The `/api/practice` addresses work the same way on the new site.

[Sign-in code](../../src/kalshi_btc_lab/auth.py) uses a username, scrypt hash, a keyed digest of session tokens and a per-session CSRF token. Eight failed attempts in a 900-second IP window can trigger throttling. Fix proxy trust if unrelated users appear to share an address. Do not edit login tables to bypass a lockout.

- `GET /login` returns a form with a hidden `csrf_token` and a corresponding login cookie. `POST /login` requires that pair, `username` and `password`. A successful response starts the `HttpOnly` session. `POST /logout` uses the signed-in form's CSRF token and revokes the session. Do not share the two tokens or log page HTML.
- `GET /` returns the dashboard. `GET /round` returns the standalone chart. Protected HTML redirects to sign-in when the session is absent. Protected API calls return 401. Public assets are limited by `PUBLIC_AUTH_PATHS` to the login style, icons, brand images and web manifest, plus `/favicon.ico`. Other static scripts and styles require sign-in. Responses use a same-origin content security policy, no framing, no sniffing and `no-store`.
- `GET /healthz` returns only `ok` to a signed-out visitor on a protected deployment. HTTP 200 means the store ping and collector process checks pass. HTTP 503 indicates failure. A signed-in response also contains mode, series, timestamp, active market, poll age, database state and counts. This does not certify price quality.

| GET route | Contents and missing-data behavior |
|---|---|
| `/api/status` | Feed, strategy and main-account status, current market, friction, index and storage aggregates. Check source timestamps. |
| `/api/current-round?since_ms=…` | In-memory round snapshot, milliseconds, available history and recent updates. Empty market when unknown. Each new round resets the client window. |
| `/api/coverage-audit` | Latest historical import audit, storage and export status |
| `/api/observations?limit=50` | Recent book observations, public trades and health events. Clamp to 1–200. Invalid limit defaults to 50. |
| `/api/replay-summary`, `/api/walk-forward` | Cached historical reports only. Both request `allow_compute=False`. While the recorder runs its fair-value strategy, only the `run-replay` and `walk-forward-study` commands refresh them. A new copy that has seen at most ten games makes a report that does not exist yet when it is asked for. |
| `/api/practice` | The first two accounts for calm prices (`hold` and `later_hold`), freshness and quality. Missing file yields empty accounts and null timestamp. |
| `/api/practice/comparisons` | The other two, `settle` and `no_stop` |
| `/api/practice/maker` | Pair summaries and queue sensitivity. Missing output becomes an empty offline response. |
| `/api/practice/research` | Atomic statistical briefing. Missing file returns 503. Read only. |
| `/api/practice/research/rounds` | [Quote coverage](quote-coverage.md) for closed games. Read-only summary with one entry per failed round. No parameters, raw price frames, account results or changes to the study. |
| `/api/practice/favorites` | [Five-Minute Favorites](dashboard.md#five-minute-favorites). `history` and `forward` are separate objects with `online`, `state`, `coverage` and 12 `recipes`. Either is null before its first report or when its file is damaged. Also returns `protocol`, `reasons` and the display threshold `minimum`. |
| `/api/practice/favorites/<history\|forward>/<recipe>` | Balance line and the newest 200 opportunities for a key such as `gap250_pct25`. An unknown experiment or key returns 404. A missing report returns 503. |
| `/api/practice/favorites/evidence` | Plain text [evidence pack](analysts.md#evaluate-five-minute-favorites) with aggregates from both experiments. Contacts no provider. Returns 503 before any report exists. |
| `/api/practice/value` | [Cheap leaders](dashboard.md#cheap-leaders): `rules`, `boundary`, `coverage` and 17 `recipes`. Returns 503 before the first report. |
| `/api/practice/value/<key>` | Balance line and the newest games of one, such as `yardstick`, with every purchase. An unknown key returns 404. |
| `/api/practice/value/now` | The last judged minute: the game, the minute, what the app knew and which recipes want to buy. Apex Live reads the same file, never this address. |
| `/api/practice/lab/status` | Current run ID, saved runs, rules hash, catalog, closure state and current balances/reservations when a plan exists |
| `/api/practice/lab/recent` | Recent totals for the four recipes for calm prices |
| `/api/practice/lab/<run>/<name>` | Use a 24-character lowercase hex run ID with `scores`, a recipe key or `slot1` through `slot4`. Older catalog keys are validated against saved scores. Unknown route names return 404. An accepted name with no published file returns 503. |

For the generic `GET /api/practice/lab/<name>` route, only `status` and `recent` are valid without a run ID. Other names return 404. If a valid report is still missing, expect 503.

Treat amounts as decimal strings where provided. Preserve native precision through arithmetic. Store timestamps in UTC, compare by opening and close, and distinguish null or an omitted field from zero. A 200 response can still contain stale data. Read state, freshness and coverage together.

## Fair Test requests

Use the owner session and its current `X-Practice-CSRF` header. [`paper.py`](script.md#everything-else-on-the-website) handles both: `paper.send("/api/practice/lab", plan)`. Only one Fair test can run at a time. The [rehearsal's check](rehearsal.md#2-prove-that-the-controls-work) starts and ends one, so never run that on a copy with real tests.

`POST /api/practice/lab` takes nonempty `application/json` with a known length up to 4,096 bytes. Send exactly the fields below to request a test. Amounts are positive dollar **strings** with up to seven digits before the decimal point and two after it. Use JSON `null` for an uncapped round. The budget and individual cash amounts still apply.

```json
{
  "budget": "100.00",
  "size": 7,
  "cap": "7.00",
  "days": 7,
  "baseline": "settle",
  "challenger": "later_hold",
  "slots": [
    {"key": "settle", "cash": "50.00", "size": 7},
    {"key": "later_hold", "cash": "50.00", "size": 7}
  ]
}
```

- Use integer `days` of 1, 7, 14 or 30 and integer sizes from 1 to 100. The top-level size standardizes the comparisons. The ordered list of one to four slots uses individual sizes. Their total cash cannot exceed the budget.
- Read `catalog` from the lab status for the current revision. The baseline and the challenger must be two different recipes. See the [recipe catalog](recipes.md) and [plan validator](../../src/kalshi_btc_lab/lab_plan.py).
- A 202 response returns the saved plan with ID, rules fingerprint, creation time, start and end. The start is the next quarter-hour at least 10 seconds away. The worker picks up that plan asynchronously. Reconcile with status before doing anything after a timeout.
- To finish early, post only `{"finish":"0123456789abcdef01234567"}` with the **actual** active run ID. A 202 includes the effective end. It will be at least the plan start and otherwise the next round boundary. Previously opened positions may still be awaiting settlement. An accepted stop preserves history.
- A 400 indicates a malformed or invalid plan, 403 a missing or wrong CSRF token, 409 a busy, stale, mismatched or reconciling lab or an invalid finish, and 503 a storage problem. Refresh and inspect the test list before resubmitting.

## Analyst requests

Use `/api/practice/analysts` as the base. Authentication must be enabled and the valid session must belong to the configured dashboard owner. The general sign-in check returns 401 for signed-out API requests on a protected installation. The analyst owner check returns 403 when that identity cannot be established, including when sign-in was disabled.

| Method and suffix | Contract |
|---|---|
| GET base | Returns `running`, `revision`, `online`, `models` with their individual `on` flags, health, report times, budget, schedule, scoring, draft queue, allowed decisions and reasons. Check `scores_current` after a change. |
| GET `/day/YYYY-MM-DD` | Returns the saved briefing through the server's blind view. Use a day present in the index. An absent or malformed day returns 404. |
| POST `/switch` | `{"target":"all","on":false,"revision":6}` pauses new work. Substitute the latest revision, and a returned `models[].id` for one analyst. Pause retains individual choices. A repeated value is harmless. A stale turn-off is honored. A stale change to on gets 409. For a page opened before the Opus upgrade, the retired ID `claude-opus-5-5` is accepted only with `on` set to `false`. That turns off the current Opus analyst. A request to enable the retired ID gets 400. |
| POST `/rate` | Send `day`, the exact random `label` from that day and integer `score` from 1 through 5. The morning must be complete with at least two blind answers. One rating per label before disclosure. |
| POST `/reveal` | Send only `day`. The briefing must be complete. Repeating reveal is harmless. Once names are known, subsequent blind ratings are rejected. |
| POST `/review` | Send `recipe` from the queue, `decision`, matching `reason` and integer `seen` equal to the previous review ID, or zero initially. A changed review conflicts. An item requiring extra protocol support cannot be approved. |

Every POST needs the current session's `X-Practice-CSRF` token and a nonempty JSON object of at most 2,048 bytes with a known length. The exact fields and types are checked. A boolean is not an integer here. Success is HTTP 200 with `{"saved":true}` after commit. A saved switch does not certify provider access. Use the next worker report and morning history to confirm a result. Invalid requests or absent queue items return 400, blocked writes 403, conflicts 409, and unavailable storage 503. Re-read the latest state after any error or uncertain response.

| Decision | Valid reason keys |
|---|---|
| `approve` | `distinct_and_testable` |
| `park` | `needs_evidence`, `needs_protocol` |
| `reject` | `already_covered`, `weak_mechanism`, `too_similar`, `unsupported` |

The review log records the owner's judgment. Approval does not modify a strategy, create a test or put money at risk. See [the complete analyst workflow](analysts.md) and [control transactions](../../src/kalshi_btc_lab/analysts/control.py).
