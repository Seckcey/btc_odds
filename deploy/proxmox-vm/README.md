# Proxmox Ubuntu VM Deployment Guide — Apex Odds (Public HTTPS + Auth)

> This guide configures a public installation with host-wide services and fixed paths. To run an agent's independent Practice copy, use the [isolated launch](../../docs/practice/launch.md). The [operator guide](../../docs/practice/operations.md) covers every worker's data and consistent backups. The [verification guide](../../docs/practice/maintenance.md) lists the synthetic checks. Do not run the public bootstrap on an existing research or shared development host.

## Recommended Proxmox VM Sizing

Based on live production telemetry and bounded Parquet/SQLite retention (`~78 MB/day` compressed trade Parquet, `~150 MB/day` gzipped raw JSONL, and `~200–350 MB` compact SQLite steady state via 12-hour hot `seen_trade_receipts` retention + on-demand cold Parquet deduplication):

| Resource | Minimum | Recommended | Notes |
| --- | --- | --- | --- |
| **OS** | Ubuntu Server 24.04 LTS | **Ubuntu Server 24.04 LTS** | Enable `qemu-guest-agent`; unattended security upgrades on |
| **vCPU Cores** | 2 vCPU | **4 vCPU (`host` CPU type)** | Keeps async collector/WebSockets + Caddy TLS isolated from DuckDB/replay queries |
| **RAM** | 4 GB | **8 GB** | ~300–500 MB steady state for collector + Caddy; headroom for multi-month DuckDB & replay |
| **Storage** | 128 GB SSD | **250 GB SSD/NVMe** | VirtIO SCSI with `Discard` + `SSD emulation`; covers multi-month gzipped raw JSONL (`~150 MB/day`) + SHA-256-manifested Zstd Parquet (`books_by_market/`, `trades_by_market/`, 6h-hot paged `brti_by_date/`, `~78 MB/day` trade Parquet) + compact SQLite (`~200–350 MB` steady state) + backups |
| **Network** | VirtIO NIC | **VirtIO NIC** | Allow inbound `22/tcp` (restrict to admin/VPN IP if possible), `80/tcp`, `443/tcp`, `443/udp` |

## Security & Web Console Architecture

- The public practice dashboard separates **Current round**, **Practice recipes**, **Past results** and **More details**. The optional [real-money app](../../apex_live/README.md) has a separate Compose project, SSH access, key, storage and explicit start button. No public route reaches it.
- `collector` binds **only** inside an internal Docker bridge network (`expose: 8000`), never directly to the host NIC.
- `caddy` terminates HTTPS on `80`/`443` (automatic Let's Encrypt when a domain is configured, or temporary `:443` `tls internal` until DNS is ready) and proxies to `site:8000` with `TRUSTED_PROXY=caddy`, `TRUSTED_PROXY_COUNT=1`, and `COOKIE_SECURE=true`. `DynamicTrustedProxyMiddleware` resolves `caddy` lazily over Docker DNS (stripping untrusted `X-Forwarded-*` headers from any non-proxy peer; use `TRUSTED_PROXY_COUNT=0` for direct loopback).
- Every dashboard and `/api/*` endpoint (except minimal `GET /healthz` returning `{"ok": true|false}`) requires a `scrypt`-verified login issuing a 256-bit HMAC-SHA256-hashed session cookie (`HttpOnly`, `SameSite=Lax`, `Secure`), per-session CSRF token on `POST` actions, strict `Content-Security-Policy` (`default-src 'self'`, zero `'unsafe-inline'`), and rolling IP brute-force lockout (`8` failed attempts / 15 min -> HTTP `429`).

## One-Command Bootstrap (Fresh Ubuntu 24.04 VM)

1. *(Optional before running)* Point an `A` (and optional `AAAA`) DNS record for your subdomain (e.g. `btc-odds.example.com`) to the Proxmox VM's public IP. You can also press **Enter** at the domain prompt for temporary IP-only HTTPS (`https://<VM-IP>/`) and attach a domain later via `kalshi-lab set-domain btc-odds.example.com`.
2. SSH into your fresh Ubuntu 24.04 VM and run:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/Seckcey/btc_odds/main/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh -o bootstrap.sh && chmod +x bootstrap.sh && ./bootstrap.sh
   ```
   *(If you switch the GitHub repository to **Private**, clone via SSH/deploy key or PAT first: `git clone git@github.com:Seckcey/btc_odds.git /tmp/btc_odds && bash /tmp/btc_odds/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh`.)*
   It refuses to run where the lab is already installed. Update that one with the [release steps](../../docs/practice/operations.md) instead.
3. What the script installs and configures automatically:
   - Installs `chrony` time sync, `unattended-upgrades`, `qemu-guest-agent`, `fstrim.timer`, `ufw`, `rsync`, `jq`, `git`, and official **Docker Engine + Compose v2**.
   - Enables UFW (`22/tcp`, `80/tcp`, `443/tcp`, `443/udp` only).
   - Creates `/srv/kalshi-btc-lab/{app,data,secrets,caddy}` with UID `1000` permissions on `data/`.
   - Prompts for domain (or blank for IP-only TLS), username, and hidden 12+ char password, builds `kalshi-btc-lab:0.2.0`, writes `/srv/kalshi-btc-lab/secrets/runtime.env` (`chmod 600`) with single-quoted `scrypt` hash and random session secret, installs [`kalshi-lab`](kalshi-lab) in `/usr/local/bin`, and optionally starts the stack.
4. Migrating existing staging data (answer `n` to "Start the stack now?" when running bootstrap):
   ```bash
   # On your staging server: stop collector first so SQLite WAL flushes cleanly
   # On the new Proxmox VM: rsync existing {raw,state,parquet,research}
   rsync -avz old-host:/path/to/old/data/{raw,state,parquet,research}/ /srv/kalshi-btc-lab/data/
   sudo chown -R 1000:1000 /srv/kalshi-btc-lab/data
   sudo docker compose -p kalshi-btc-lab-public -f /srv/kalshi-btc-lab/app/deploy/proxmox-vm/compose.public.yaml up -d --no-build
   ```

## Upgrading an existing practice installation

Create `/srv/kalshi-btc-lab/data/quiet/prices` and `/srv/kalshi-btc-lab/data/quiet-comparisons/report` as UID 1000 before the upgrade. Both networkless practice services read `raw` and `state` read-only. The first five accounts and original price snapshot belong to `quiet` in `data/quiet`. The 25 new accounts belong to `comparisons` in `data/quiet-comparisons/trials.sqlite3`. Preserve both databases and their journals. The dashboard mounts only the new report folder read-only. The comparison service has no network, trading credentials or path to the original price file.

Check free space on the mounted filesystem and measure daily growth. Full WebSocket capture can exceed 2 GB per day even after compression. Older storage estimates above may cover only a subset of the feeds. Preserve existing archives and allow for uncompressed open rounds and backups.

When adding the comparisons to an existing five-account installation, choose a window with no open orders or positions. After loading the tested image, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps collector comparisons`. Leave the existing `quiet` service running. Check both health indicators, recent timestamps in `data/quiet/results.json` and `data/quiet-comparisons/report/results.json`, and the groups under **Practice recipes**. An incomplete first round has no new purchases. To roll back the comparisons, stop only `comparisons`, retain its ledger, and restore the previous image and manifest for the collector. Verify the original accounts and prices are current.

### Price handoff and the round coverage report

For this update the affected services are `collector` and `discovery`. The latter writes the new coverage file beside the existing briefing through its existing networkless container. The web service keeps only its read-only view of those reports. Do not give the dashboard a new mount for the Comparisons ledger. There are no new exchange credentials, API billing settings or trading rules to configure.

1. Use the application's release lock. Record exact images, Compose files and overrides for each service separately, including any previously pinned discovery image. Check the new source, test results and the images' actual application files. Compare the manual `lab_plan.RULES` and automatic `discovery.design.VERSION` with the running studies. Resolve any mismatch before resuming a study. Keep all studies, databases, raw files, archive manifests and backups in place.
2. Schedule the shared collector restart only after the real-money operator confirms a safe, stopped and flat interval with no pending orders. Confirm current quotes and check all Practice wallets for open positions and pending orders. Wait for an eligible window early in a game. The restart itself can lose samples and disqualify that game.
3. Pin the tested image and use the established Compose project, files and overrides. Update only `collector` using `up -d --no-build --no-deps --wait collector`. Check health, login, fresh prices on both readers, ledger continuity and the current Fair test. Update `discovery` separately with `up -d --no-build --no-deps --wait discovery`. Keep the other consumer containers running at their original image IDs.
4. Confirm that discovery has no network, its existing cohort still has its expected version and recorded rounds, and both report timestamps advance. A signed-out browser must get HTTP 401 from `/api/practice/research/rounds` on an authenticated installation. In **Research**, check the displayed time range and match the failures to both readers. Follow [quote coverage](../../docs/practice/quote-coverage.md) through an hourly opening and an ordinary quarter-hour change. Keep restart rounds in the audit record.
5. If a regression requires rollback, restore the saved manifest, override and previous image for the affected service in its original project. A collector rollback requires the same safe restart checks. A discovery-only rollback may leave an aging coverage file. Keep every database and study record, then verify the old service, reports, quotes and unrelated container identities. Never recreate the entire stack for this change.

### Add Five-Minute Favorites

This adds one networkless paper service, `favorites`, and a new dashboard page. The collector is recreated once because the page and its read-only mount live there. The collector's recording logic, the discovery command and mounts, every existing ledger and the analyst prompts are unchanged. There is no new key, port, setting or migration.

1. Take the application release lock. Record the image ID of every running service, the manifest and the source revision. Confirm that the new image keeps `lab_plan.RULES` and `discovery.design.VERSION`, so no running study is interrupted. Check free space. The replay reads every recorded game once and yields at a one-minute load of 3.5 or under 2 GiB free.
2. As UID 1000, create the folder **before** anything mounts it. Otherwise Docker creates it as root and the service cannot write.
   ```bash
   mkdir -p /srv/kalshi-btc-lab/data/favorites/report
   stat -c '%u' /srv/kalshi-btc-lab/data/favorites /srv/kalshi-btc-lab/data/favorites/report
   ```
   Both lines must print `1000`.
3. Follow the shared restart checks under [Price handoff](#price-handoff-and-the-round-coverage-report), step 2. The real-money operator must confirm a safe, stopped and flat interval, because the restart interrupts the shared feed. Practice wallets should have no open or pending orders. Use the first minutes of a game.
4. With the tested image tagged, recreate only the collector and start the new service. Use the installation's own project name and overrides.
   ```bash
   docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector
   docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait favorites
   ```
   The live test begins at the next quarter hour and the replay starts beside it. Nothing needs to be switched on. The first start fixes the boundary between the two for good.
5. Check that `favorites` has network mode `none`, that both files in `data/favorites/report` advance and that every other container kept its image ID. Signed out, `/api/practice/favorites` must return 401. Signed in, open **Five-minute favorites** and compare the start time and coverage. After the first cutoff the game must be counted, even if no wallet qualified. Confirm the original accounts, quotes, Fair test and research are current.
6. Leave a running `analysts` container alone. Its new mount only lets an operator [print the evidence pack](../../docs/practice/analysts.md#evaluate-five-minute-favorites). It takes effect the next time that service is recreated for its own reasons, with its own image overlay and outside its morning run.

**Rollback.** Stop only `favorites`. Its paper wallets hold nothing real, and any cutoff missed while it is stopped is recorded as a miss. Then restore the previous collector image and manifest and recreate only `collector`, after the same restart checks. If only the new service is at fault, leave the collector alone. The page then says that its figures are out of date. **Keep `data/favorites`.** Starting the same version again resumes both ledgers. Deleting them would start a different experiment and lose the forward record.

A release that changes the favorites rules cannot open these ledgers, and the service will refuse to start. The shared broker, fees, order book and practice reader are [part of those rules](../../src/kalshi_btc_lab/favorites/README.md#two-experiments). Before a release that touches them, either leave `favorites` on its current image or move to a new folder on purpose and keep the old one. Compare `rules` in `data/favorites/report/forward.json` with `python -c "from kalshi_btc_lab.favorites.rules import RULES; print(RULES)"` in the new image.

### Fair tests upgrade

Under the application release lock, verify the practice source, image, existing account IDs, fresh quotes and empty orders and positions on both desks. Use the early part of a new round. Retain the previous public manifest and immutable collector and maker images. Preserve the original practice and fee ledgers and journals. No existing ledger migration is required.

Create `/srv/kalshi-btc-lab/data/lab` with child directories `inbox` and `report`, all owned by UID 1000 and writable only by the owner. The collector mounts only the inbox for writing and the reports for reading. The new networkless lab service only writes its own directory. It needs read-only access to public price files, market state and both practice ledger directories. Keep the inbox, report and all run databases together for recovery.

With the tested practice image tagged, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector maker lab`. Verify all three health checks, advancing prices and refreshed maker and lab reports. Confirm all 37 accounts and their original ledger fingerprints. The new authenticated routes under `/api/practice/lab` should reject signed-out requests. Signed-in users can inspect **Fair tests** and sort **Practice recipes**. The lab remains idle until a user starts a test. Only a new test creates its own database, never an account connection.

For rollback, stop only `lab`. Keep its files. Restore the previous image tag and public manifest, recreate only `collector maker` with `--no-build --no-deps --wait`, and recheck the original accounts and feeds. Preserve new fee records. Earlier maker code ignores the added queue fields. A subsequent rules change leaves the saved results available and marks any unfinished test interrupted. Start a fresh test to use the new rules.

### Add the practice Fee test

For an existing 37-account installation, use the application release lock and check the collector, practice accounts and private desk for open orders and positions. Use an empty window near the start of a round. Save the previous collector image, public manifest and source revision for rollback. Preserve all existing databases and journals.

Create `/srv/kalshi-btc-lab/data/maker` and its `report` subdirectory as UID 1000. Keep the original `raw`, `state` and `quiet-comparisons` directories readable by UID 1000. With the tested practice image loaded and tagged, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector maker`. Leave the other services running. The new networkless process only writes its own ledger and summary. It starts with the next full round and can recover saved practice signals across restarts.

Verify both services are healthy, the original accounts are intact, prices are fresh and `data/maker/report/results.json` shows two recipes. Check the signed-in **Fee test** tab. The first pair may take several rounds. A stale source, missing trade history or unconfirmed result is never a win. Unverifiable observations are excluded after a retry period and missing official results after 24 hours.

To roll back, stop only `maker`, keep its directory, restore the previous collector image tag and manifest, and recreate only `collector` with `--no-deps --no-build --wait`. Check the original dashboard, quotes and service health again.

### Price recovery and execution trials

Use the app release lock for the full change. Check for pending orders or open positions across the collector, practice accounts and private desk. Prefer the beginning of a round before new purchases can start. Save each running image ID and tag it for rollback, including an older `quiet` image if different. Retain both Compose files, all ledgers, journals and cohort starts. Never copy account credentials into a test or a release bundle.

This upgrade changes all three practice services. With the tested images loaded, use `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector quiet comparisons` and separately `docker compose -f apex_live/compose.yaml up -d --no-build --no-deps --wait desk`. Leave Caddy untouched. Verify health, fresh quotes, the original 5 and 25 account IDs and history, seven new accounts in `data/quiet-comparisons/execution_v2.sqlite3`, and the desk's previous connection and stop state. Allow for an incomplete first round. Do not start trading as a release test.

Before switching versions ensure all seven older execution accounts are idle. Preserve `execution.sqlite3` and its journals. Version 2 uses new account IDs and a separate file with no balance transfers. Check `execution_version` equals 2, record the UTC changeover and compare the before and after history of the 30 continuing accounts and the seven retired accounts. The collector counts silence and stale refreshes separately from startup. The reader rebuilds recent price history on reconnect. These changes affect which prices are usable across all groups.

Each practice directory has its own `observations.sqlite3` for feed quality and skipped signals. This history starts with the upgrade. If unavailable, the worker retries after a minute and keeps handling prices. On rollback, restore the recorded service images and manifests under the same lock after checking for new positions. Preserve all data, including the new execution and observation files. Earlier versions cannot manage trades opened in the new group or honor the private sales-only mode.

For a collector-only update, use the same checks and specify only `collector`. A healthy container can still fall behind. Check the change in usable price counts, late batches, reconnects and the longest pause during background replay. The collector with WebSocket access limits Python thread slices to a requested 0.1 ms while serving. It fetches up to 200 recent trades per market in one batch when SQLite supports JSON. Only the writer thread already holding the batch lock reuses it for each frame. Other threads still acquire the shared file lock. A reconnect obtains a new snapshot and cannot recover missed intermediate prices.

### Optional analysts

**Upgrading an existing Opus installation.** The [Opus 5.6 change](../../PAPER_RESEARCH.md#upgrading-the-opus-analyst) affects both `collector`, which serves Settings, and the isolated `analysts` worker. Updating the worker alone leaves the old model label and controls on the page. Use the established release lock, verify a quiet analyst ledger and preserve the previous image IDs and Compose overrides. Arrange a stop window for any real-money readers of the feed before recreating the collector. Deploy the matching dashboard and worker without changing other services. Keep the read-only discovery and favorites inputs and both persistent analyst directories. Confirm fresh quotes, the same controls and monthly cap, six available analysts, the published 5.6 entry and an unchanged schedule. Keep new work paused if you need to roll back. An older worker cannot interpret new model IDs or later switch changes. Preserve both ledgers, stop the worker and verify compatibility before resuming it.

**Adding the worker to a matching dashboard.** This starts only the isolated `analysts` worker. The collector and every other service keep running unchanged. See the [analyst guide](../../PAPER_RESEARCH.md#optional-analysts) for what is sent, the rates and the first run. The host needs Python 3.12 for the wizard.

**Before the release, on the development VM `8west-lab` only.** Never run this check on the production server `btc-bets` or as part of its release lock. From the root of the reviewed source checkout on `8west-lab`, test the image with that checkout's wizard. The check uses synthetic keys, no network and no app data. The examples in this section call the image `apex-analyst-worker:reviewed-sha`. Replace `reviewed-sha` with the reviewed commit and use the same name in the test and the overlay.

```bash
docker run --rm --name apex-analyst-activation-test --pull never --network none -v "$PWD/deploy/proxmox-vm/analyst_setup.py:/app/deploy/proxmox-vm/analyst_setup.py:ro" apex-analyst-worker:reviewed-sha python -m pytest -rs -p no:cacheprovider tests/test_analysts_activation.py
```

Every test in this one file must pass with zero skipped, including the wizard tests. A skip means the wizard was not checked. The owner does not need to run this. Start the steps below on `btc-bets` only after it passes.

1. Take the application release lock. Load the tested image that includes `first_on_connection` under its own release tag, such as `apex-analyst-worker:reviewed-sha`. A worker-only release can leave the common tag in the manifest unchanged, and this one does. Record the image ID the worker used before, if any.
2. Still under the lock, bring the server's checkout to the exact reviewed commit of that release. The wizard is a host script and is not in the image, so loading the image does not install it. Run the commands in this and the later steps from this folder.
   ```bash
   cd /srv/kalshi-btc-lab/app
   git status --porcelain
   git rev-parse HEAD
   ```
   The status must print nothing. If it lists a change, stop and find out why instead of discarding it. Record the printed commit for rollback, then move forward.
   ```bash
   git fetch origin
   git merge --ff-only <full reviewed commit>
   git rev-parse HEAD
   git status --porcelain
   git ls-files --error-unmatch deploy/proxmox-vm/analyst_setup.py
   ```
   The commit must now equal the reviewed one, the status must again print nothing and the last command must print the wizard's path. Stop if the fast-forward is refused. This changes no running container.
3. As the UID 1000 account, prepare the folders before the worker first starts. Otherwise Docker creates a missing one as root and the wizard refuses it.
   ```bash
   mkdir -p /srv/kalshi-btc-lab/data/analysts/control /srv/kalshi-btc-lab/data/analysts/worker/report
   install -d -m 700 /srv/kalshi-btc-lab/analyst-setup ~/apex-release
   stat -c '%u %a' /srv/kalshi-btc-lab/analyst-setup
   ```
   The last command must print `1000 700`. If this account cannot create the folder, ask the server administrator to prepare it with that owner and mode.
4. Save a private overlay outside the source tree. This guide uses `~/apex-release/analysts-image.yaml` as an example. Another private folder works too if you use its path in the command below. The overlay holds only the exact tested image for this one service. Leave the manifest itself unchanged.
   ```yaml
   services:
     analysts:
       image: apex-analyst-worker:reviewed-sha
   ```
   Apply it each time you start or recreate the worker. Without it, Compose goes back to the common tag.
   ```bash
   docker compose -p kalshi-btc-lab-public --profile analysts -f deploy/proxmox-vm/compose.public.yaml -f ~/apex-release/analysts-image.yaml up -d --no-build --no-deps --pull never --wait analysts
   ```
   Confirm that the running worker has the tested image ID and that no other container was recreated. Without `settings.json` the worker stays healthy and sends nothing.
5. Open the wizard for the owner in a normal terminal window. It checks that the server's own name is `btc-bets` and that the account has UID 1000.
   ```bash
   ssh -t -o StrictHostKeyChecking=yes <user>@btc-bets python3 -I -B /srv/kalshi-btc-lab/app/deploy/proxmox-vm/analyst_setup.py
   ```
6. Turn on the chosen analysts under **Settings** (`/#settings`) or **Research → Analysts**. Both views share the same switches. See [operator controls and connection states](../../docs/practice/analysts.md). Steps 5 and 6 can happen in either order. The first paid calls start about a minute after both are done and the practice summary is current. If that summary is about to expire, the run waits for the next one. If the readers are still finishing a round, it waits for them for up to ten minutes.
7. The wizard checked only the format of each key. Access is verified by the first actual reply, so look at every analyst's status. A first run with a bad key can fail and does not repeat that day. After a later key change, the status still describes earlier replies until the next one arrives. Then check the worker's health, the first results, the recorded cost and a next run on the following morning. Compare the first charges with each provider's usage page.

The shared pause control on that page stops new requests. To roll back, stop only `analysts`. Keep `data/analysts` and the setup folder. Never copy key files into a release bundle, backup archive or message.

### Add the Paper site and recipe tests

This adds two services beside a running recorder. It restarts nothing that Live or a study depends on. Go one step at a time and watch four games after each. Stop the newest piece if the load stays at 3.0 for five minutes, or if two games in a row have far more late quotes than usual.

1. Take the release lock. Check that CI passed and that the three study fingerprints match the running studies. Record every container's image and start time.
2. Build the merged commit on another machine. Load the image here early in a game as `kalshi-btc-lab:site-1` and `kalshi-btc-lab:recipe-tests-1`. Don't move any existing tag. Bring the server's checkout to the same commit.
3. Create `data/site`, `data/recipe-tests`, `data/recipe-tests/report` and `data/recipe-tests/inbox`, each owned by UID 1000. Check the owner of `data/recipe-tests` itself, because the wallets go there. Create `secrets/site.env` with mode 600. It holds the same username and password hash as `runtime.env`, the same cookie, session and proxy settings, and its **own** new session secret. It holds no Kalshi key. Don't print the values.
4. Early in a game, run `up -d --no-build --no-deps recipe-tests` and watch. Then do the same for `site`. Neither is public yet.
5. When no analyst work is due, stop the analyst worker. Save a copy of the Caddy file, then write `reverse_proxy site:8000` into the **same** file. Validate and reload it: `docker exec kalshi-btc-lab-caddy caddy validate --config /etc/caddy/Caddyfile`, then `caddy reload` the same way. Read the file inside the container to be sure it changed.
6. Pin the analyst worker's exact image in `/srv/kalshi-btc-lab/images.yaml` and start it. Check its image, switches, spending limit and schedule.
7. Install the new [`kalshi-lab`](kalshi-lab) in `/usr/local/bin`. Older copies can restart the recorder.
8. Check sign-in, fresh prices, and that every other container still has its old start time.

To undo it, see [going back to the old pages](../../docs/practice/operations.md#going-back-to-the-old-pages).

## Day-to-Day Management (`kalshi-lab`)

- `kalshi-lab status` — container health & disk growth
- `kalshi-lab logs collector` — follow live collector logs
- `kalshi-lab set-domain btc-odds.example.com` — enable Let's Encrypt HTTPS once DNS points to the VM
- `kalshi-lab set-kalshi-key --live-is-stopped` — install a read-only Kalshi API key in its own file under `/srv/kalshi-btc-lab/keys` for WebSocket order-book deltas & BRTI. The old key stays until you delete it
- `kalshi-lab replay --live-is-stopped` — run Phase B L2 replay in CLI
- `kalshi-lab reset-password` — change the dashboard sign-in, sign everyone out and restart only the website
- `kalshi-lab start|stop|restart site recipe-tests` — touch only the services you name

It refuses anything that could restart the recorder while Apex Live runs, or move a study to another version. [All its rules](../../docs/practice/operations.md#the-server-helper).
