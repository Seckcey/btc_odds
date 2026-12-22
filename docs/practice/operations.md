# Operating and recovering a Practice instance

[Handbook](README.md) · [Launch](launch.md) · [Settings and API](interfaces.md) · [Tests and code map](maintenance.md)

This guide uses the **independent** workspace and `pc` function from the launch guide. Commands assume Bash, the recorded project ID and that exact working directory. Public deployments have different paths, networking and services. Use the [VM runbook](../../deploy/proxmox-vm/README.md) for that layout. Do not test a procedure against a shared price feed. An interruption in its collector may also interrupt any other service that relies on those quotes.

## Where the information goes

1. The collector discovers the current `KXBTC15M` market. It records public REST responses and, when configured and available, authenticated market-data WebSocket receipts. A receipt records **when the collector learned a fact**. A message can arrive after its exchange timestamp.
2. The collector keeps the operational database, the original event tape, analytical exports and its own historical paper engine. The `site` service answers the browser. The recorder keeps the old pages as a way back. The separate Practice readers consume mounted inputs and save their own simulations. They do not submit exchange orders.
3. Quiet and Comparisons independently follow the same observations. Maker pairs its reconstructions to comparison activity. Fair tests use a frozen plan and separate ledger. Discovery replays sealed rounds, records exclusions and publishes one aggregate briefing. A submitted plan does not replace the automatic study.
4. Favorites judges each new game live at five minutes before the close and replays older recorded games in a low-priority process. It has two ledgers of its own and reads only the receipts and the market state.
5. Recipe tests plays your own tests on the same receipts, each with its own wallet. It also publishes the current game and the comparison totals for the pages. The website reads those files and writes only its sign-in database, two request folders and the analyst switches.
5. The optional analyst process reads the statistical briefing and the owner's saved controls. It alone receives hosted AI configuration. Its API requests can cost real money. The dashboard reads published reports and writes local settings and reviews. An analyst's text cannot change the mechanisms above.

```mermaid
flowchart LR
  R[Market data] --> C[Collector and web]
  C --> F[Raw receipts and state]
  F --> Q[Quiet]
  F --> T[Comparisons]
  F --> M[Maker]
  T --> M
  F --> L[Fair tests]
  C --> I[Plan inbox]
  I --> L
  Q --> D[Discovery]
  T --> D
  F --> D
  F --> E[Five-Minute Favorites]
  E --> V
  D --> B[Statistical briefing]
  B --> A[Optional AI worker]
  C --> S[Owner controls]
  S --> A
  A <--> P[Hosted model APIs]
  Q --> V[Practice reports]
  T --> V
  M --> V
  L --> V
  B --> V
  A --> V
  V --> C
```

Arrows show information flow. The implementation uses files, SQLite and atomic JSON publication between containers. Discovery and Lab also receive the Quiet and Comparisons folders. The diagram omits lock files and historical caches.

## Service reference

The values below come from the [root manifest](../../compose.yaml). Memory, CPU and PID limits are **per container**. Allow additional capacity for the operating system, build, tests, backups and other authorized workloads. Each service runs with UID/GID 1000 and a read-only root filesystem. Writable paths are explicit mounts or temporary filesystems.

| Compose service | Main job and network | Memory / CPUs / PIDs | Health probe |
|---|---|---|---|
| `collector` | Web, poller, WebSocket, archive and older engine. Connected by default, isolated in the rehearsal. | 1024m / 1.00 / 256 | HTTP `/healthz` on internal port 8000 |
| `quiet` | Five initial paper recipes, network disabled | 512m / 0.75 / 64 | `quiet/results.json` age < 30 s |
| `comparisons` | 25 comparison accounts and seven execution cases, network disabled | 1024m / 0.90 / 64 | `quiet-comparisons/report/results.json` age < 30 s |
| `lab` | Fair tests and shared wallet, network disabled | 896m / 0.90 / 64 | `lab/report/status.json` age < 45 s |
| `maker` | Fee experiment, network disabled | 384m / 0.60 / 64 | `maker/report/results.json` age < 90 s |
| `discovery` | Background statistical research, network disabled | 768m / 0.50 / 48 | `discovery/report/brief.json` age < 100 s |
| `favorites` | Five-Minute Favorites live test and history replay, network disabled | 768m / 0.75 / 48 | `favorites/report/forward.json` age < 45 s |
| `recipe-tests` | Your recipe tests, the current game and comparison totals, network disabled, low CPU priority | 512m / 0.75 / 48 | `recipe-tests/report/status.json` age < 45 s |
| `site` | The five Paper pages. No Kalshi key and no recorder database. Low CPU priority. | 384m / 0.50 / 48 | HTTP `/healthz` on internal port 8000 |
| `analysts` | Optional `analysts` profile, dedicated egress network, no published port | 384m / 0.25 / 48 | `analysts/worker/report/index.json` age < 100 s |

Health probes check the service or file modification time. A healthy worker can be publishing “waiting” while it lacks useful data. Confirm the **contents** of reports, not just the container color. The public reverse proxy is a separate service. An offline rehearsal needs neither that proxy nor the analyst profile.

## Owner access

For a first **connected** installation, run this in the new workspace after preparing the [connected definition](launch.md#collecting-new-evidence) and before starting the collector. Use a private interactive terminal. The block refuses a populated `runtime.env`. It asks twice for a new password, keeps it inside a subshell and writes the application's password hash and session secret. The username is `researcher`. Use a password manager. The file belongs outside Git and outside the Docker build context.

```bash
# step: owner
cd "$RUN"
umask 077
set +x
test ! -s runtime.env
(
  read -r -s -p 'New Practice password (12+ characters): ' pw
  printf '\n'
  read -r -s -p 'Repeat the password: ' again
  printf '\n'
  test "$pw" = "$again" && test "${#pw}" -ge 12 || exit 1
  HASH=$(printf '%s\n' "$pw" | docker run --rm -i --network none "$PAPER_IMAGE" \
    python -m kalshi_btc_lab.cli hash-password --stdin)
  unset pw again
  SESSION=$(docker run --rm --network none "$PAPER_IMAGE" \
    python -m kalshi_btc_lab.cli generate-secret)
  test -n "$HASH" && test -n "$SESSION" || exit 1
  chmod 600 runtime.env
  cat > runtime.env <<EOF
EXECUTION_MODE=paper_readonly
KALSHI_SERIES_TICKER=KXBTC15M
AUTH_ENABLED=true
DASHBOARD_USERNAME=researcher
DASHBOARD_PASSWORD_HASH='$HASH'
DASHBOARD_SESSION_SECRET='$SESSION'
COOKIE_SECURE=false
TRUSTED_PROXY_COUNT=0
DATA_DIR=/data
RESEARCH_DIR=/data/research/kalshi_research
HTTP_HOST=0.0.0.0
HTTP_PORT=8000
EOF
)
test -s runtime.env
pc config -q
```

The sample uses plain HTTP **only on a loopback endpoint behind a private tunnel**. For HTTPS set `COOKIE_SECURE=true` and configure proxy trust for the actual trusted reverse proxies. A secure cookie sent to an HTTP-only address can cause a sign-in loop. Never solve a proxy issue by disabling owner authentication. Set the optional market-data variables only for an independently authorized reader as shown in the [connected guide](launch.md#collecting-new-evidence). The provider keys for AI go to a [different worker-only directory](analysts.md#provisioning-a-separate-instance).

For password recovery, the host operator should generate a new hash and session secret privately, retain the other runtime values, protect the file and recreate the collector in an agreed maintenance window. Preserve single quotes around the hash for Compose. A plain restart does not reload an env file. Expect previous sessions to require a fresh login after secret rotation. Do not place passwords, secrets, cookies or expanded configuration in logs or issues.

## File and database map

All first-column paths below are relative to **`$RUN/data` on the host**. The same host folder can have a different name inside each worker. A file may be absent before its first observation. Older installations may also have legacy ledgers. Preserve them for history.

| Path | Contents and writer |
|---|---|
| `state/kalshi_lab.sqlite3` | Collector store. Market metadata, book/trade/index observations, data health, experiment registry, paper orders and episodes, authentication and export state. |
| `raw/date=YYYY-MM-DD/market=<ticker>/` | Receipt files by stream, including `orderbook_ws.jsonl` and compressed `.jsonl.gz` segments. `market=_global` contains series-level data. Preserve sealed prefixes and any later suffixes. |
| `parquet/` | Analytical partitions `books_by_market`, `trades_by_market` and `brti_by_date`, the published replay and walk-forward summaries and their caches. Keep export manifests consistent with state. |
| `logs/` | Application log location. Container stdout/stderr also follows the manifest's log rotation. Keep diagnostic excerpts private and scrubbed. |
| `quiet/` | `practice.sqlite3`, `prices/`, `observations.sqlite3`, `results.json`, and reader lock. Mounted at `/quiet` in Quiet and read-only under `/data/quiet` in the collector. |
| `quiet-comparisons/` | `trials.sqlite3` and `execution_v2.sqlite3` hold independent ledgers. Some earlier installs have `execution.sqlite3`. Observation evidence and `report/results.json` accompany them. The collector sees only the report at `/data/comparisons`. |
| `maker/` | `maker.sqlite3` stores the cohort start and paired observations in `start` and `pairs`. `report/results.json` feeds the fee page. |
| `lab/inbox/` | `plan.json`, optional `finish.json` and `submit.lock`. The web server writes requests here. Never synthesize a new plan by editing these files. |
| `lab/` and `lab/report/` | Worker lock, one `<id>.sqlite3` per test, `status.json`, `recent.json`, then `<id>/plan.json`, `scores.json`, per-recipe and per-slot JSON histories under the report directory. |
| `discovery/` | `research.db` with `cohorts` and `rounds`, `worker.lock`, optional operator `PAUSE` and `report/brief.json`. The container writes under `/research`. The [coverage report](quote-coverage.md) lives alongside the briefing in `report/rounds.json`. |
| `favorites/` | `forward.db` and `history.db`, one ledger per experiment with `meta`, `games` and `entries`. Two lock files and an optional operator `PAUSE`. `report/` holds `forward.json`, `history.json` and one file per wallet in `forward/` and `history/`. The container writes under `/favorites`. The dashboard sees only the report at `/data/favorites`. |
| `recipe-tests/inbox/` | One `<id>.json` for each requested test and `<id>.stop` for each stop. The website writes them. |
| `recipe-tests/` and `recipe-tests/report/` | One `<id>.sqlite3` wallet per test, then `status.json`, `game.json`, `compare.json`, `accounts.json` (a copy of the first five accounts, so the website never sees that ledger) and a folder of results per test. |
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

## The server helper

The server's `kalshi-lab` command is [this file](../../deploy/proxmox-vm/kalshi-lab). It never builds, downloads or updates anything.

| Command | What it does |
|---|---|
| `kalshi-lab status`, `kalshi-lab logs site` | Look only |
| `kalshi-lab start\|stop\|restart` with `site`, `recipe-tests`, `analysts` or `caddy` | Touches only the names you give |
| `kalshi-lab reset-password` | Saves the new sign-in, signs everyone out and restarts only the website |
| Anything on `collector`, `set-kalshi-key`, `replay` | Refuses until you stop Apex Live and add `--live-is-stopped` |
| Anything on a study (`quiet`, `comparisons`, `maker`, `lab`, `favorites`, `discovery`) | Refuses. A restart could move it to another version and end its study. |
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

## Routine checks and recovery

When a new game appears late or a reader loses prices, start with [the per-round coverage checks](quote-coverage.md). Compare the two reader records, the scheduled opening, market selection and the first fresh book. Preserve the original timestamps, even if the price stream recovers later. If the briefing advances but the new round list is absent or stale, verify the discovery image, command, output directory and report mount first. The dashboard does not need direct access to the Comparisons database.

From the recorded instance directory with its own `pc` function, inspect `pc --profile analysts ps -a`. An unconfigured analyst service can be absent. Inspect one worker privately with `pc logs --tail 80 discovery`. Do not publish logs, headers or full config output. For the specified project only, inspect service state, report age and disk space without displaying contents.

```bash
# step: status
cd "$RUN"
pc --profile analysts ps -a
df -h "$RUN/data"
du -sh "$RUN/data"/*
python3 - <<'PY'
from pathlib import Path
import time
for name in ("quiet/results.json", "quiet-comparisons/report/results.json",
             "maker/report/results.json", "lab/report/status.json",
             "discovery/report/brief.json", "discovery/report/rounds.json",
             "favorites/report/forward.json", "favorites/report/history.json",
             "analysts/worker/report/index.json"):
    p = Path("data") / name
    print(name, round(time.time() - p.stat().st_mtime, 1) if p.is_file() else "absent")
PY
```

Ages are seconds. Compare them with the health thresholds above. Check measurements again after the next publication. During an ongoing study, record gaps, interventions and version changes in the log. Mark the interval around a collector outage for coverage review.

| Symptom | Check first | Recovery |
|---|---|---|
| A container already exists, or the port is taken | Resolved project, container name, image and port | Choose a new project or unused loopback port. Leave unrelated instances running. |
| Restart loop or no reports | File owners, mount targets, available space, container state, read-only errors | Correct only the new instance's ownership and mounts. Confirm exactly one writer per ledger. Preserve the original data. |
| Login redirects repeatedly or writes return 403 | Cookie scheme, proxy count, current login, session and CSRF values | Use the right origin, sign in again and refresh. Check cookies shared by multiple ports on one host. |
| Collector is healthy but nothing moves | Offline overlay, active market, source timestamps, sequence and fee evidence | Offline is expected in the tutorial. On a connected host check the authorized feed, network and local clock. Record gaps. |
| Quiet or Comparisons is absent or old | Worker health, raw and state mounts, read permissions, lock holder | Restore the input path and the single owner. Wait for usable observations. Never enter invented fills. |
| Discovery is waiting or yielding | `discovery/PAUSE`, both reader timestamps, storage, host load | Clear the cause. A reader outside −2 to +30 seconds of age delays work. At one-minute load ≥ 3.5 the worker yields. It also pauses at 1,790,000,000 bytes in `research.db` or below 2 GiB free. A replay over ten minutes can be excluded. |
| Favorites restarts or never reports | Owner of `data/favorites` and its `report` folder, free space, one running copy, a message that the ledger was created under other rules | Correct the ownership of the new folder. Shared broker, fee, order book and reader code count as rules, so an unrelated release can cause this. Restore the previous image, or keep the old folder and point a new one at the new rules. Never delete or edit a ledger to make it start. |
| Favorites history is waiting or yielding | `favorites/PAUSE`, host load ≥ 3.5, free space under 2 GiB, a game still settling or being sealed | Clear the cause. It pauses around every cutoff so the live test comes first. A game without a result, settlement time or complete recording is decided a day after it closed. An imported market never waits. |
| Favorites counts many lost games | The reasons under **Which games are counted?** | Compare them with [quote coverage](quote-coverage.md). Missing BRTI, targets or books come from the recording. "Nothing proves that the order book feed was still running" means the updates stopped or skipped a number around the cutoff. A quiet market alone does not cause it. Never fill anything in. |
| Fair test conflicts or waits | Current and pending IDs, rules hash, heartbeat, end and unresolved settlements | Refresh the test list. Let previous work reconcile. Use **Finish** for the active plan. Preserve inbox and ledger together. |
| Analysts are on with no new briefing | Worker profile, master switch, report age, local schedule, key and allowance | Consult [analyst states](analysts.md). Resolve missing credit with the provider or turn those analysts off. Never retry an uncertain billed call by deleting an attempt. |
| A result changed after restoring | Revision, image ID, input hashes, clock, overlays, incomplete journals | Stop the restored writer. Compare against the preserved snapshot and original versions. Keep divergences in the log. |

An authorized operator can pause **Discovery only** by creating `$RUN/data/discovery/PAUSE` and resume by removing only their own marker. The marker leaves earlier results intact. It does not pause collection, Fair tests or existing analyst settings. In the same way `$RUN/data/favorites/PAUSE` pauses only the Favorites history replay. The live Favorites test keeps running. Stopping the `favorites` service stops both, and every cutoff it misses is recorded as a miss. **Pause all calls** in Settings controls the hosted analysts. Treat each action separately.

## Backup and restore

These steps apply to the independent directory from this handbook. The example **stops every service in that project** to get one consistent snapshot. For an active research host, schedule the interruption, check consumers and in-flight work, pause optional AI dispatch, wait for outstanding attempts and record the cutoff first. This interrupting procedure is unsuitable for an uncoordinated shared feed. Confirm enough space for both an archive and a restored copy. The example assumes ordinary folders without symlinks and trusted, instance-local override files.

```bash
# step: backup
cd "$RUN"
umask 077
test "$(pwd -P)" = "$RUN"
test "$KALSHI_DATA_ROOT" = "$RUN/data"
test "$(realpath "$RUN/data")" = "$RUN/data"
test -d "$RUN/data/state"
test -z "$(find data -type l -print -quit)"
pc --profile analysts stop --timeout 90
test -z "$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT")"
BACKUP=$(mktemp -d "$RUN/backup-XXXXXXXX")
tar -czf "$BACKUP/practice.tar.gz" data revision image-id own.yaml offline.yaml
(cd "$BACKUP" && sha256sum practice.tar.gz > archive.sha256 && sha256sum -c archive.sha256)
printf 'Keep privately %s\n' "$BACKUP"
```

The evidence bundle should also include protected copies of test outputs, manifests, hashes, registration notes, the source commit and recoverable image. Use `docker image save "$PAPER_IMAGE"` to a private archive if the exact build must be recoverable without a registry. A mutable base image or dependency index can change a later build. Keep the archive digest independently, copy the encrypted backup off the host, verify it there and follow the owner's retention policy. A checksum alone does not identify who created a file. Protect database archives as private data.

The command intentionally excludes `runtime.env`, the setup directory, credentials, `rehearsal-login`, source clone and separate research imports. Arrange secure recovery or fresh issuance of any needed credentials separately. Preserve the port and feed mount definitions privately. Never upload any instance folder as documentation.

Restore only a trusted archive into an **empty sibling of the original data directory**. The next block uses `BACKUP` from the prior step. In another shell, set it to the exact verified directory first. SQLite checks may recover journals in the copy, so run them there. Leave the source and archive untouched.

```bash
# step: restore
cd "$RUN"
(cd "$BACKUP" && sha256sum -c archive.sha256)
RESTORE=$(mktemp -d "$RUN/restore-XXXXXXXX")
tar --no-same-owner -xzf "$BACKUP/practice.tar.gz" -C "$RESTORE"
cmp revision "$RESTORE/revision"
cmp image-id "$RESTORE/image-id"
python3 - "$RESTORE/data" <<'PY'
import pathlib, sqlite3, sys
from contextlib import closing
root = pathlib.Path(sys.argv[1]).resolve(strict=True)
assert (root / "state/kalshi_lab.sqlite3").is_file()
count = 0
for p in sorted(root.rglob("*")):
    if p.is_file() and p.suffix in (".db", ".sqlite", ".sqlite3"):
        with closing(sqlite3.connect(p.as_uri() + "?mode=rw", uri=True)) as db:
            rows = db.execute("PRAGMA quick_check").fetchall()
            if rows != [("ok",)]:
                raise SystemExit("Database needs review: " + str(p.relative_to(root)))
        count += 1
print("SQLite files checked", count)
PY
```

A database check verifies structure. Also compare the last study and Fair test IDs, frozen rules, coverage, last settled interval, report totals, control revision, reserved API costs and ledger history against the recorded cutoff. Verify the raw receipt partitions, export manifests and any external imports. Use the [offline replay command](interfaces.md#command-line) against the copy. A networkless rehearsal normally has no real market records to replay.

### Start again safely

- **Resume the original** after a successful backup with `pc up -d --no-build --wait --wait-timeout 180 collector quiet comparisons lab maker discovery favorites recipe-tests site`. Restore the optional worker separately only if it was intended to run and its current cost history is intact. Check freshness and newly sealed observations before using the interval.
- **Exercise the restore** using another isolated workspace pinned to the archived source and image. Point its data root to the verified copy only. Use fresh, private owner access and the offline overlay. Retain that project's own names and paths. Leave analyst egress off. Do not run the tutorial's mutating smoke plan against restored history. Confirm the same records through read-only views. Stop the verifier before considering a cutover.
- **Recover a failed host** by keeping the prior writer offline and preserving its files. Reconcile any events, reviews, orders, charges or outstanding reservations newer than the backup. A restored spending ledger can understate current usage and a stale worker may repeat requests. When reconciled, bind the verified data to one replacement project with its own approved credentials. Restore network access only for the intended collection and analyst services.
- **Retire a temporary project** with `pc --profile analysts down` after recording evidence. This removes that project's containers and networks. It preserves bind-mounted data and local images. Verify by project label. Never prune the host to retire an instance.

## Upgrade and rollback

1. Record the full running revision, image IDs, manifest overrides, service status, current research version, active test and any analyst work in progress. Compare the proposed source with the running revision. Identify changes to schema, cost accounting, data collection and scientific protocol.
2. Use a second clean directory, unique tags, the [verification suite](maintenance.md) and an offline restore rehearsal. Do not run two project names against one writable data root. Keep the original image and verified rollback snapshot. A change to documentation alone needs no container restart.
3. Schedule a gap if a running process must change. Check any downstream dependency before interrupting the collector. Snapshot the original. Apply the exact tested image and reviewed manifests to the intended services. Do not force an irreversible migration as part of an image refresh.
4. Check owner login, heartbeat, feed continuity, research version, balances and controls, then the next eligible complete round. A restart during a round can cause an exclusion. Do not splice that gap into a clean result. Keep evidence before and after the release.
5. On failure, isolate the new writer. Restore the previous image and compatible manifests. Restore a verified data copy only if required and after preserving newer state. Reconcile attempts, credentials and any lost intervals. Document the failed revision and recovery. A different rules fingerprint may require a new study rather than pooling across releases.
