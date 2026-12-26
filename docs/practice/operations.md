# Running a copy

[Handbook](README.md) · [Run your own copy](launch.md) · [Update a copy](update.md) · [Settings and API](interfaces.md) · [Tests and code map](maintenance.md)

This page is for a private copy made with [Run your own copy](launch.md). A server made with the installer has other paths and names. For that one, read the [server guide](../../deploy/proxmox-vm/README.md) first.

To work with a copy, load its settings. This also gives you `pc`, which is Docker Compose for this copy and nothing else.

```bash
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
pc ps
```

A copy from an older guide has no `shell.sh`. [An update](update.md) adds it.

## Routine checks and recovery

Run this every day. It only reads. Every line says `ok` or `PROBLEM`.

```bash
python3 "${PAPER_PARENT:-$HOME/paper-work}/current/check.py"
```

**No `check.py` there?** Then the copy is from an older guide. This adds the newest check and runs it. It changes nothing else, so the copy keeps recording. If `current` is missing too, run [the find step](update.md#1-find-the-copy) first.

```bash
# step: add-check
(
set -euo pipefail
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
curl -fsS https://raw.githubusercontent.com/Seckcey/btc_odds/main/docs/practice/launch.md |
  sed -n "/^cat > check.py <<'PY'\$/,/^PY\$/p" | sed '1d;$d' > check.py.new
test -s check.py.new
mv check.py.new check.py
python3 check.py
)
```

`healthy` means that a program runs and writes its report. Only fresh prices and clean games prove that the copy records. For the reason behind a failed game, open **Games** or read [Check a gap between games](quote-coverage.md).

To see a program's last messages, load the settings and run `pc logs --tail 80 collector`, or another program's name. Logs are private, so don't post them.

| What you see | Check first | Fix |
|---|---|---|
| `HTTP 401` from the price feed | The key ID, the key file and the clock | Add the matching pair with the [key step](launch.md#5-add-the-kalshi-key), then run the [start step](launch.md#6-start). Kalshi shows a private key only once, so a lost one means making a new key. |
| Prices never recorded, and no error | `pc logs --tail 80 collector`. Is there a key at all? | Without a key, or with a wrong path, the recorder silently uses only slow public prices. Run the key step. It says what is missing. |
| The recorder crashes again and again | `memory` in the check. A limit of 1 GB is too low. | [Update the copy](update.md). It raises the limit to 4 GB. The computer needs 8 GB in all. |
| Many games fail with `late first book` or `pause` | The clock, the load (`uptime`) and other heavy programs on the computer | Keep the clock in step. Give the copy four cores. Move heavy work elsewhere. |
| Messages about bad index times, or nearly every game fails | `timedatectl` | A clock that is a second or two off makes good prices look old. Turn on time sync. |
| Fewer clean games right after a start | How long ago the recorder started | If something is missing or does not add up when the recorder starts, it reads all its old trade files again, which slows prices until it ends. Version `8fb62e7` and older can also do that when nothing is wrong. With months of history it can take over 20 minutes. Wait for the second or third full game. |
| The disk is filling up | `du -sh data/*` in the copy's folder | Add disk space. Under 2 GB free, Research, the favorites history and the price history pause. Nothing deletes old recordings. Never delete them by hand while the copy runs. Ask the owner what to keep. |
| The page does not open | The port in `site-port`, and the tunnel | The website has its own port. The recorder's port shows the old pages. |
| Signing in leads back to the sign-in page | `COOKIE_SECURE` in `runtime.env` | `true` needs an `https` address. For a plain `http` tunnel it must be `false`. |
| "Too many attempts" at the sign-in | | Wait 15 minutes. Forgot the password? [Change it](#change-the-password). |
| `is unhealthy` or `dependency failed to start` while starting | `uptime`. A load far above the number of cores means that the computer is busy. | Wait two minutes and run the [start step](launch.md#6-start) again. It starts only what is missing. If the same program fails again, read its last messages as above. |
| A program is `unhealthy`, but its page or report is current | The load | Its health check ran out of time. It recovers by itself. Move heavy work elsewhere. |
| `port is already allocated`, or a container already exists | `docker ps`. Another copy or program has it. | Write an unused port into `port` or `site-port`, run the start step again and tell the owner the new port. Leave other programs running. |
| Restart loop or no reports | File owners, mount targets, available space, container state, read-only errors | Correct only the new instance's ownership and mounts. Confirm exactly one writer per ledger. Preserve the original data. |
| A button answers 403 | Cookie scheme, proxy count, current login, session and CSRF values | Use the right origin, sign in again and refresh. Check cookies shared by multiple ports on one host. |
| `quiet`, `comparisons` or `lab` ends and starts again by itself, and its messages say `attempt to write a readonly database` | The version in the copy's `revision` file | A false alarm from SQLite. Nothing is damaged, but the game in progress is lost. [Update the copy](update.md). Versions after `41e7941` ask again and only write `Asking again.` in their messages. Does one of those still end this way? Check that the recorder runs. Its next save repairs the file. Never let a reader write in `state`. |
| Quiet or Comparisons is absent or old | Worker health, raw and state mounts, read permissions, lock holder | Restore the input path and the single owner. Wait for usable observations. Never enter invented fills. |
| Discovery is waiting or yielding | `discovery/PAUSE`, both reader timestamps, storage, host load | Clear the cause. A reader outside −2 to +30 seconds of age delays work. At one-minute load ≥ 3.5 the worker yields. It also pauses at 1,790,000,000 bytes in `research.db` or below 2 GiB free. A replay over ten minutes can be excluded. |
| `recipe-tests` starts again and again, and its messages say `No module named kalshi_btc_lab.start_reader` or `Name the reader to start` | The version of its image. On a server, that is `kalshi-btc-lab:recipe-tests-1`. | The image is older than the Compose file. Give it the image of the same version. The tests are safe, but they miss every game until then. |
| `recipe tests` in the check says that a test can not be opened | `pc logs --tail 80 recipe-tests`, the owner of `data/recipe-tests`, free disk space | It keeps trying by itself. Correct the cause. Never delete or edit the test's file. |
| Cheap leaders says **Not enough Bitcoin prices from the last hours** | How long the recorder has been running | A new copy needs about 3¼ hours of Bitcoin prices before the first decision. After a longer outage it needs them again. |
| Cheap leaders restarts or never reports | Owner of `data/value` and its `report` folder, free space, one running copy, a message that the wallets belong to other rules | Correct the ownership. Were the rules changed? Restore the previous image, or keep the old folder and start a new one. Never delete or edit `wallets.db` to make it start. |
| Favorites restarts or never reports | Owner of `data/favorites` and its `report` folder, free space, one running copy, a message that the ledger was created under other rules | Correct the ownership of the new folder. Shared broker, fee, order book and reader code count as rules, so an unrelated release can cause this. Restore the previous image, or keep the old folder and point a new one at the new rules. Never delete or edit a ledger to make it start. |
| Favorites history is waiting or yielding | `favorites/PAUSE`, host load ≥ 3.5, free space under 2 GiB, a game still settling or being sealed | Clear the cause. It pauses around every cutoff so the live test comes first. A game without a result, settlement time or complete recording is decided a day after it closed. An imported market never waits. |
| Price history stands still, or `waiting` in its report doesn't fall | `state` in `data/price-history/report/status.json`, `price-history/PAUSE`, host load ≥ 3.5, free space under 2 GB | Clear the cause. New games go first. Old recordings wait until the load is lower. [What it saves](price-history.md). |
| Favorites counts many lost games | **Why some games were left out** on its page | Compare them with [quote coverage](quote-coverage.md). Missing BRTI, targets or books come from the recording. "Nothing proves that the order book feed was still running" means the updates stopped or skipped a number around the cutoff. A quiet market alone does not cause it. Never fill anything in. |
| Fair test conflicts or waits | Current and pending IDs, rules hash, heartbeat, end and unresolved settlements | Refresh the test list. Let previous work reconcile. Use **Finish** for the active plan. Preserve inbox and ledger together. |
| Analysts are on with no new briefing | Worker profile, master switch, report age, local schedule, key and allowance | Consult [analyst states](analysts.md). Resolve missing credit with the provider or turn those analysts off. Never retry an uncertain billed call by deleting an attempt. |
| A result changed after restoring | Revision, image ID, input hashes, clock, overlays, incomplete journals | Stop the restored writer. Compare against the preserved snapshot and original versions. Keep divergences in the log. |

You can pause three background jobs without stopping anything else. Create the empty file `data/discovery/PAUSE` to pause Research, `data/favorites/PAUSE` to pause the favorites history, or `data/price-history/PAUSE` to pause the price history. Remove your own file to go on. The live favorites test keeps running. To pause the AI analysts, use **Pause all calls** in Settings.

## Change the password

The username is `researcher` unless you changed it in `runtime.env`. In a terminal, this asks for a new password. Without one it makes a random password and saves it in `first-login`. The file with the old password is deleted, also an `owner-login` from an older copy. Everyone signs in again afterwards. Was it cut off? Run it again.

```bash
# step: password
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
exec 9> .lock
if ! flock -n 9; then echo "Another step is still running here. Wait until it has ended."; exit 1; fi
NEW=
if [ -t 0 ]; then
  IFS= read -r -s -p 'New password, 12 or more characters. Leave it empty for a random one: ' NEW
  echo
fi
SAVE=no
if [ -z "$NEW" ]; then
  SAVE=yes
  NEW=$(openssl rand -hex 16)
elif [ "${#NEW}" -lt 12 ]; then
  echo "That is too short. Nothing was changed."
  exit 1
fi
PAGES=site
if ! pc config --services | grep -x site > /dev/null; then PAGES=collector; fi  # An old version has no website of its own.
HASH=$(printf '%s\n' "$NEW" | docker run --rm -i --network none "$PAPER_IMAGE" python -m kalshi_btc_lab.cli hash-password --stdin)
SESSION=$(docker run --rm --network none "$PAPER_IMAGE" python -m kalshi_btc_lab.cli generate-secret)
grep -vE '^DASHBOARD_(PASSWORD_HASH|SESSION_SECRET)=' runtime.env > runtime.env.new
printf "DASHBOARD_PASSWORD_HASH='%s'\nDASHBOARD_SESSION_SECRET='%s'\n" "$HASH" "$SESSION" >> runtime.env.new
if [ "$SAVE" = yes ]; then printf '%s\n' "$NEW" > first-login.new; fi
# The new password is ready. Only now does the old one go.
mv runtime.env.new runtime.env
rm -f owner-login  # Some older copies kept it there.
if [ "$SAVE" = yes ]; then
  mv first-login.new first-login
  echo "The new password is in $RUN/first-login"
else
  rm -f first-login
fi
pc up -d --no-build --no-deps --wait "$PAGES"
)
```

This restarts only the website, so no game is lost. In a version before `000e71e` it has to restart the recorder instead, which costs a game. The recorder's old pages keep the old password until the recorder next starts. They are on the port in the `port` file and only reachable from this computer. If the old password leaked, run `pc up -d --no-build --wait` too. That restarts the recorder and costs a game.

## HTTPS in front of a private copy

Skip this if an SSH tunnel is enough. To open the pages from anywhere, run a reverse proxy such as Caddy on the same computer. Send your address to `http://127.0.0.1:` plus the number in `site-port`. Never publish the recorder's port, and never change `127.0.0.1` in `shell.sh`.

Then set these three lines in `runtime.env` and run `pc up -d --no-build --wait` early in a game:

```text
COOKIE_SECURE=true
TRUSTED_PROXY_COUNT=1
TRUSTED_PROXY=*
```

The star trusts whoever can reach the port. That is only your own computer, as long as the port stays on `127.0.0.1`. The proxy must set `X-Forwarded-For` and `X-Forwarded-Proto` itself, as Caddy does. From then on, sign in at the `https` address only.

## How the parts fit together

1. The **recorder** (`collector`) finds the current game and saves what Kalshi sends, with the time each message arrived. It also keeps the main database and the old pages.
2. The **readers** play recipes on those files, each with its own ledger: `quiet` and `comparisons` (two accounts for calm prices each), `value` (Cheap leaders), `favorites` (Five-minute favorites), `maker` (Buy now or wait), `lab` (Fair tests) and `recipe-tests` (your own tests, the current game and the totals). They have no network and never send an order.
3. **Research** (`discovery`) replays finished games, keeps score and explains why games failed.
4. **Price history** (`price-history`) turns every finished recording into prices and odds in 30-second steps, [for your own studies](price-history.md). No recipe uses it.
5. The **website** (`site`) reads the reports and shows them. It writes only its sign-ins, your requests and the analyst switches. It has no Kalshi key.
6. The optional **analysts** read the research summary and call AI providers. They are the only part that costs money.

```mermaid
flowchart LR
  K[Kalshi] --> C[Recorder]
  C --> F[(Recordings)]
  F --> R[Readers with pretend money]
  F --> D[Research]
  F --> H[(Price history)]
  R --> D
  R --> P[(Reports)]
  D --> P
  P --> S[Website]
  S -- your tests and switches --> R
  D --> A[AI analysts, optional]
  A --> P
```

## Service reference

The values below come from the [root Compose file](../../compose.yaml). The [install guide](launch.md#3-settings) raises the recorder to 4096m and 2.00. Memory, CPU and PID limits are **per container**. Allow additional capacity for the operating system, build, tests, backups and other authorized workloads. Each service runs with UID/GID 1000 and a read-only root filesystem. Writable paths are explicit mounts or temporary filesystems.

| Compose service | Main job and network | Memory / CPUs / PIDs | Health probe |
|---|---|---|---|
| `collector` | The recorder: prices, main database, archive, the older engine and the old pages. The only core service that talks to Kalshi. | 1024m / 1.00 / 256. A copy from the guide has 4096m / 2.00. | HTTP `/healthz` on internal port 8000 |
| `quiet` | The accounts `hold` and `later_hold`, network disabled | 512m / 0.75 / 64 | `quiet/results.json` age < 30 s |
| `comparisons` | The accounts `settle` and `no_stop`, network disabled | 1024m / 0.90 / 64 | `quiet-comparisons/report/results.json` age < 30 s |
| `lab` | Fair tests and shared wallet, network disabled | 896m / 0.90 / 64 | `lab/report/status.json` age < 45 s |
| `maker` | Buy now or wait, network disabled | 384m / 0.60 / 64 | `maker/report/results.json` age < 90 s |
| `discovery` | Background statistical research, network disabled | 768m / 0.50 / 48 | `discovery/report/brief.json` age < 100 s |
| `favorites` | Five-Minute Favorites live test and history replay, network disabled | 768m / 0.75 / 48 | `favorites/report/forward.json` age < 45 s |
| `value` | [Cheap leaders](recipes.md#cheap-leaders), network disabled | 512m / 0.75 / 48 | `value/report/results.json` age < 45 s |
| `recipe-tests` | Your recipe tests, the current game and comparison totals, network disabled, low CPU priority | 512m / 0.75 / 48 | `recipe-tests/report/status.json` age < 45 s |
| `price-history` | Prices and odds of finished games in 30-second steps, network disabled, low CPU priority | 512m / 0.50 / 48 | `price-history/report/status.json` age < 120 s |
| `site` | The five Paper pages. No Kalshi key and no recorder database. Low CPU priority. | 384m / 0.50 / 48 | HTTP `/healthz` on internal port 8000 |
| `analysts` | Optional `analysts` profile, dedicated egress network, no published port | 384m / 0.25 / 48 | `analysts/worker/report/index.json` age < 100 s |

`quiet`, `comparisons`, `lab` and `recipe-tests` start through [`start_reader`](../../src/kalshi_btc_lab/start_reader.py). It runs the reader unchanged and asks the recorder's database again when SQLite wrongly calls it read-only. `price-history` does that by itself.

Health probes check the service or file modification time. A healthy worker can be publishing “waiting” while it lacks useful data. Confirm the **contents** of reports, not just the container color. The public reverse proxy is a separate service. An offline rehearsal needs neither that proxy nor the analyst profile.

## File and database map

All paths in the first column are inside the copy's `data` folder. The same host folder can have a different name inside each worker. A file may be absent before its first observation. Older installations may also have legacy ledgers. Preserve them for history.

| Path | Contents and writer |
|---|---|
| `state/kalshi_lab.sqlite3` | Collector store. Market metadata, book/trade/index observations, data health, experiment registry, paper orders and episodes, authentication and export state. |
| `raw/date=YYYY-MM-DD/market=<ticker>/` | Receipt files by stream, including `orderbook_ws.jsonl` and compressed `.jsonl.gz` segments. `market=_global` contains series-level data. Preserve sealed prefixes and any later suffixes. |
| `parquet/` | Analytical partitions `books_by_market`, `trades_by_market` and `brti_by_date`. A game is added after it closes. Also the replay and walk-forward summaries and their caches. While the collector runs its fair-value strategy, which needs a Kalshi key and index prices, it does not refresh those two, so use [their commands](interfaces.md#command-line). Keep export manifests consistent with state. |
| `logs/` | Application log location. Container stdout/stderr also follows the manifest's log rotation. Keep diagnostic excerpts private and scrubbed. |
| `quiet/` | `practice.sqlite3`, `prices/`, `observations.sqlite3`, `results.json`, and reader lock. Mounted at `/quiet` in Quiet and read-only under `/data/quiet` in the collector. |
| `quiet-comparisons/` | `trials.sqlite3` holds the accounts. It and `quiet/practice.sqlite3` also keep the records of recipes that the app no longer has. Installs from before that change have `execution_v2.sqlite3` or `execution.sqlite3` too, which nothing reads now. Observation evidence and `report/results.json` accompany them. The collector sees only the report at `/data/comparisons`. |
| `maker/` | `maker.sqlite3` stores the cohort start and paired observations in `start` and `pairs`. `report/results.json` feeds the fee page. |
| `lab/inbox/` | `plan.json`, optional `finish.json` and `submit.lock`. The web server writes requests here. Never synthesize a new plan by editing these files. |
| `lab/` and `lab/report/` | Worker lock, one `<id>.sqlite3` per test, `status.json`, `recent.json`, then `<id>/plan.json`, `scores.json`, per-recipe and per-slot JSON histories under the report directory. |
| `discovery/` | `research.db` with `cohorts` and `rounds`, `worker.lock`, optional operator `PAUSE` and `report/brief.json`. The container writes under `/research`. The [coverage report](quote-coverage.md) lives alongside the briefing in `report/rounds.json`. |
| `favorites/` | `forward.db` and `history.db`, one ledger per experiment with `meta`, `games` and `entries`. Two lock files and an optional operator `PAUSE`. `report/` holds `forward.json`, `history.json` and one file per wallet in `forward/` and `history/`. The container writes under `/favorites`. The dashboard sees only the report at `/data/favorites`. |
| `value/` | `wallets.db` holds every judged minute, every purchase and every result of the Cheap leaders. The database refuses later changes. `report/` holds `results.json`, `now.json` with the last decision, and one file per recipe in `recipes/`. The website and Apex Live see only the report, at `/data/value` and `/input/value`. |
| `recipe-tests/inbox/` | One `<id>.json` for each requested test and `<id>.stop` for each stop. The website writes them. |
| `recipe-tests/` and `recipe-tests/report/` | One `<id>.sqlite3` wallet per test, then `status.json`, `game.json`, `compare.json`, `accounts.json` (a copy of the accounts `hold` and `later_hold`, so the website never sees that ledger) and a folder of results per test. |
| `price-history/` | `samples.sqlite3` holds `games`, `samples` and `columns`. `results.sqlite3` holds `results` and `returns`, apart on purpose, so a study can't see an answer early. `changes/date=YYYY-MM-DD/<ticker>.csv.gz` has every price change of one game. Also `report/status.json` and an optional operator `PAUSE`. [How to read them](price-history.md). |
| `site/sign-in.sqlite3` | The website's own sessions and lockouts. Private. Losing it only signs people out. |
| `analysts/control/control.db` | The web server commits `changes`, `ratings`, `reveals` and `reviews`. The optional worker reads the controls at `/control`. |
| `analysts/worker/` | `state/analysts.db` contains `meta`, `batches`, `jobs`, `attempts` and `proposals`. `report/index.json` and `report/day-YYYY-MM-DD.json` expose a bounded view. The writer retains a lock. The index lists at most 90 daily batches and 100 queued ideas. |

The collector's `/data/research` is a **separate read-only import** from `$RUN/research`. Keep any authorized package and its provenance alongside a backup, subject to its distribution terms. Runtime credentials, AI setup files and the optional reader key are outside the data tree. The image contains none of them when built with the launch procedure.

### What to retain

- The [collector schema](../../src/kalshi_btc_lab/storage.py) groups operational records by sessions, markets, observations and health events. It also keeps `paper_orders`, `paper_episodes`, `coordinator_decisions`, `experiment_safety_latches`, `experiment_cohort_starts`, `research_import_audit`, `parquet_export_manifest`, `seen_trade_receipts` and internal counters and state. The auth tables contain private material. Never publish the database.
- Analysts and Fair tests each have their own ledgers. Keep journals, `-wal` and `-shm` sidecars with their databases. Backing up only the collector would lose test state, paired work, saved switches, attempt history and cost accounting.
- The [exporter](../../src/kalshi_btc_lab/analytics.py) uses a six-hour hot window for BRTI. The receipt store uses a 12-hour hot window for trade deduplication. These are internal retention thresholds, not instructions to delete old partitions. Tape and exports may hold evidence absent from the hot store.
- The [reader health tables](../../src/kalshi_btc_lab/practice_health.py) include `rounds`, `missed` and `changed_signal`. A missed or interrupted round is evidence about coverage. Preserve it even when excluded from a comparison.
- Preserve locked study definitions, version hashes, outcomes, input quality and unsuccessful hypotheses. Never remove a lock or clear a stale result as a substitute for identifying its owner and failure mode.

## Backup and restore

A backup needs the copy to stop for a moment, so that all files belong together. Do it in the first two minutes of a game. If the AI analysts are on, press **Pause all calls** in Settings first and wait until none of them is working. An interrupted call may still cost money, and it is never repeated.

```bash
# step: backup
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
exec 9> .lock
if ! flock -n 9; then echo "Another step is still running here. Wait until it has ended."; exit 1; fi
rm -f backup-*.part  # What an interrupted backup left behind.
# What runs now, or ran when an earlier backup was cut off. The list stays here until all of it runs again.
RUNNING=$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.oneoff=False --format '{{.State}} {{.Names}}' |
  while read -r state name; do if [[ "$state" == r* ]] || grep -qsxF "$name" .running; then echo "$name"; fi; done)
echo "$RUNNING" > .running
start_again() {  # Whatever happened, the same programs start again.
  CODE=$?
  if [ -n "$RUNNING" ] && ! docker start $RUNNING > /dev/null; then
    echo "NOT EVERYTHING STARTED AGAIN. Do the start step of the install guide now."
    exit 1
  fi
  rm -f .running
  exit "$CODE"
}
trap start_again EXIT
if [ "$(df --output=avail -k . | tail -1)" -lt "$(du -skL --exclude=raw data | cut -f1)" ]; then echo "Not enough free disk space"; exit 1; fi
KEEP=(data revision own.yaml)
for file in image-id local.yaml port site-port; do if [ -f "$file" ]; then KEEP+=("$file"); fi; done
FILE="backup-$(date -u +%Y%m%d-%H%M%S).tar.gz"
if [ -n "$RUNNING" ]; then docker stop -t 90 $RUNNING > /dev/null; fi
tar -h --exclude=data/raw -czf "$FILE.part" "${KEEP[@]}"
mv "$FILE.part" "$FILE"
sha256sum "$FILE" | tee "$FILE.sha256"
)
```

Look two minutes later with `check.py` whether it records again. Was the block cut off? Then the copy may be off. Run the block again.

**It leaves out the recordings** in `data/raw`, because they are by far the biggest part. Without them a restored copy keeps all results, accounts, tests and the finished [price history](price-history.md), but past games can't be played again. To save them too, copy the finished days to another disk or computer. The copy keeps recording meanwhile, and next time only the new days are sent. First make a folder there. Then run `export RECORDINGS=` with its full path, such as `/mnt/backup/raw` or `me@nas:/backup/raw`.

```bash
# step: copy-recordings
(
RECORDINGS=${RECORDINGS:?Set RECORDINGS to a folder on another disk or computer}
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
# Without the two newest days, because the recorder may still pack those.
mapfile -t DAYS < <(ls -d data/raw/date=* | head -n -2)
if [ "${#DAYS[@]}" -eq 0 ]; then echo "There is no finished day yet"; exit 0; fi
# A folder for this copy alone. What is saved already never changes.
rsync -a --ignore-existing "${DAYS[@]}" "$RECORDINGS/$PROJECT/"
echo "Saved ${#DAYS[@]} days, up to ${DAYS[-1]#*=}, in $RECORDINGS/$PROJECT"
)
```

About a backup file:

- **Passwords and keys** are left out on purpose: `runtime.env`, `first-login`, `private-feed` and `analyst-setup`. A restored copy gets new ones. `local.yaml` is in the file, so keep no secrets there.
- **Move the file to another computer.** A backup on the same disk doesn't help when the disk fails. It holds private data, so never upload it to a public place.

**Restore.** Make a new copy with [steps 1 to 4 of the install guide](launch.md#1-check-the-computer), and don't start it. Set `export BACKUP=FILE` and unpack the backup into the new copy. This also checks the databases, and whether every study in them can go on with this version.

```bash
# step: restore
(
BACKUP=${BACKUP:?Set BACKUP to the backup file first}
set -euo pipefail
BACKUP=$(realpath "$BACKUP")
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
HAS=$(find data ! -type d -print -quit)
if [ -n "$HAS" ]; then echo "This copy already has data. Use a new one."; exit 1; fi
if [ -f "$BACKUP.sha256" ]; then (cd "$(dirname "$BACKUP")" && sha256sum -c "$(basename "$BACKUP").sha256"); fi
if ! tar -tf "$BACKUP" data/state/kalshi_lab.sqlite3 > /dev/null; then echo "The main database is not in this file"; exit 1; fi
tar --no-same-owner -xf "$BACKUP" data
LINKS=$(find data ! -type d ! -type f -print -quit)
if [ -n "$LINKS" ]; then echo "There are links in this backup. Don't start this copy."; exit 1; fi
python3 check.py --databases data
# The same version has the same rules. Another one must have them too.
if [ "$(tar -xOf "$BACKUP" revision 2> /dev/null || true)" != "$(cat revision)" ]; then python3 check.py --fits "$PAPER_IMAGE"; fi
echo "The data is in place"
)
```

- **Recordings.** Copy the saved ones into the new copy before its start, such as `rsync -a /mnt/backup/raw/apex-paper-ab12cd34/ ~/paper-work/current/data/raw/`. Research plays every game again half an hour after it began, and a game without its recording counts as missed for good.
- **Moving to another computer?** First copy the finished days, as above, while the old copy still records. Then stop it for good with `pc --profile analysts stop`, make the backup and restore it. Before you start the new copy, put all recordings into its `data/raw`, also the last two days straight from the old one. No game is recorded between the stop and the start.
- **It says `STOP`?** Then don't start this copy. Make another one at the backup's own version. Before the step that gets the code, run `PAPER_VERSION=$(tar -xOf "$BACKUP" revision) && export PAPER_VERSION`. Is that one older than `000e71e`? Then set `PAPER_VERSION=000e71e49f56c3b1fe9d6a5f08fe7cb6d2c5056b`. It has the same rules.
- **The old copy must be off for good** before the new one starts. Two copies of one ledger drift apart, and with AI analysts on, both would spend money.
- **AI analysts stay off** until the owner has compared the costs with the provider. The new copy doesn't know what the old one spent after the backup, so its monthly limit would allow too much.

Then go on with the Kalshi key and the start.

**Moving a copy that someone started with `docker compose up` in a clone.** In that clone, run `docker compose down`, then `git rev-parse HEAD > var/revision`, then `tar -h -C var -cf ~/old-copy.tar data revision`. That file is the `BACKUP` for the block above. It includes the recordings.

## Update

| Installed with | Steps |
|---|---|
| The private copy's guide | [Update a copy](update.md) |
| The server installer, in `/srv/kalshi-btc-lab` | [Update a server](../../deploy/proxmox-vm/README.md#update-a-server) |

[What changed](update.md#what-changed) says what each version means for a copy that already runs.

## Remove a copy

Ask the owner first. This removes the programs and keeps every file:

```bash
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
pc --profile analysts down
```

The folder and the image named in `$PAPER_IMAGE` stay until someone deletes them. Never use a Docker command that cleans up the whole computer.

## The server helper

The server's `kalshi-lab` command is [this file](../../deploy/proxmox-vm/kalshi-lab). It never builds, downloads or updates anything.

| Command | What it does |
|---|---|
| `kalshi-lab status`, `kalshi-lab logs site` | Look only |
| `kalshi-lab start\|stop\|restart` with `site`, `recipe-tests`, `price-history`, `analysts` or `caddy` | Touches only the names you give |
| `kalshi-lab reset-password` | Saves the new sign-in, signs everyone out and restarts only the website |
| Anything on `collector`, `set-kalshi-key`, `replay` | Refuses until you stop Apex Live and add `--live-is-stopped` |
| Anything on a study (`quiet`, `comparisons`, `maker`, `lab`, `favorites`, `value`, `discovery`) | Refuses. A restart could move it to another version and end its study. |
| `kalshi-lab update` | Refuses. Follow the release steps. |

`analysts` starts only when `/srv/kalshi-btc-lab/images.yaml` gives it an image of its own. The helper asks Compose which image would really run and refuses the shared one. That file is a normal Compose file and can pin any service.

A password reset also makes new session secrets, so every signed-in browser has to sign in again. The recorder keeps the old password and the old sessions until it restarts. That matters as soon as anyone can reach the old pages, so read the next section before you go back to them.

`set-kalshi-key` saves the new key in its own file and switches the key and its ID together. It then waits for prices that only a signed-in feed sends. If the recorder does not start or no such prices come within 90 seconds, it puts the old pair back, restarts the recorder and says whether that worked. If the command is cut off, run it again. It starts by putting back the last pair that worked.

## Going back to the old pages

1. Find out whether the password was reset since the new pages went live. If it was, the recorder still accepts the old password and old sessions. Get the owner's approval to stop Apex Live, stop it, then run `kalshi-lab restart collector --live-is-stopped`. Check that the old password is refused and that prices are fresh before Live starts again. Never skip this step or do it after step 3. If you are not sure, treat it as reset.
2. Stop the analyst worker. It stays off until its version matches the pages.
3. Put back the saved Caddy file by writing into the existing file, not by replacing it. Validate it, then reload Caddy.
4. Check the sign-in page, then stop `site` and `recipe-tests`.

The recorder, the studies and every ledger stay as they are. Recipe tests keep their files. A test marks the games it missed as not counted when it starts again.
