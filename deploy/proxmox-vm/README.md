# Proxmox Ubuntu VM Deployment Guide — Apex Odds (Public HTTPS + Auth)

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
- `caddy` terminates HTTPS on `80`/`443` (automatic Let's Encrypt when a domain is configured, or temporary `:443` `tls internal` until DNS is ready) and proxies to `collector:8000` with `TRUSTED_PROXY=caddy`, `TRUSTED_PROXY_COUNT=1`, and `COOKIE_SECURE=true`. `DynamicTrustedProxyMiddleware` resolves `caddy` lazily over Docker DNS (stripping untrusted `X-Forwarded-*` headers from any non-proxy peer; use `TRUSTED_PROXY_COUNT=0` for direct loopback).
- Every dashboard and `/api/*` endpoint (except minimal `GET /healthz` returning `{"ok": true|false}`) requires a `scrypt`-verified login issuing a 256-bit HMAC-SHA256-hashed session cookie (`HttpOnly`, `SameSite=Lax`, `Secure`), per-session CSRF token on `POST` actions, strict `Content-Security-Policy` (`default-src 'self'`, zero `'unsafe-inline'`), and rolling IP brute-force lockout (`8` failed attempts / 15 min -> HTTP `429`).

## One-Command Bootstrap (Fresh Ubuntu 24.04 VM)

1. *(Optional before running)* Point an `A` (and optional `AAAA`) DNS record for your subdomain (e.g. `btc-odds.example.com`) to the Proxmox VM's public IP. You can also press **Enter** at the domain prompt for temporary IP-only HTTPS (`https://<VM-IP>/`) and attach a domain later via `kalshi-lab set-domain btc-odds.example.com`.
2. SSH into your fresh Ubuntu 24.04 VM and run:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/Seckcey/btc_odds/main/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh -o bootstrap.sh && chmod +x bootstrap.sh && ./bootstrap.sh
   ```
   *(If you switch the GitHub repository to **Private**, clone via SSH/deploy key or PAT first: `git clone git@github.com:Seckcey/btc_odds.git /tmp/btc_odds && bash /tmp/btc_odds/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh`.)*
3. What the script installs and configures automatically:
   - Installs `chrony` time sync, `unattended-upgrades`, `qemu-guest-agent`, `fstrim.timer`, `ufw`, `rsync`, `jq`, `git`, and official **Docker Engine + Compose v2**.
   - Enables UFW (`22/tcp`, `80/tcp`, `443/tcp`, `443/udp` only).
   - Creates `/srv/kalshi-btc-lab/{app,data,secrets,caddy}` with UID `1000` permissions on `data/`.
   - Prompts for domain (or blank for IP-only TLS), username, and hidden 12+ char password, builds `kalshi-btc-lab:0.2.0`, writes `/srv/kalshi-btc-lab/secrets/runtime.env` (`chmod 600`) with single-quoted `scrypt` hash and random session secret, runs unit tests inside the container, installs `/usr/local/bin/kalshi-lab`, and optionally starts the stack.
4. Migrating existing staging data (answer `n` to "Start the stack now?" when running bootstrap):
   ```bash
   # On your staging server: stop collector first so SQLite WAL flushes cleanly
   # On the new Proxmox VM: rsync existing {raw,state,parquet,research}
   rsync -avz old-host:/path/to/old/data/{raw,state,parquet,research}/ /srv/kalshi-btc-lab/data/
   sudo chown -R 1000:1000 /srv/kalshi-btc-lab/data
   kalshi-lab start
   ```

## Upgrading an existing practice installation

Create `/srv/kalshi-btc-lab/data/quiet/prices` and `/srv/kalshi-btc-lab/data/quiet-comparisons/report` as UID 1000 before the upgrade. Both networkless practice services read `raw` and `state` read-only. The first five accounts and original price snapshot belong to `quiet` in `data/quiet`. The 25 new accounts belong to `comparisons` in `data/quiet-comparisons/trials.sqlite3`. Preserve both databases and their journals. The dashboard mounts only the new report folder read-only. The comparison service has no network, trading credentials or path to the original price file.

Check free space on the mounted filesystem and measure daily growth. Full WebSocket capture can exceed 2 GB per day even after compression. Older storage estimates above may cover only a subset of the feeds. Preserve existing archives and allow for uncompressed open rounds and backups.

When adding the comparisons to an existing five-account installation, choose a window with no open orders or positions. After loading the tested image, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps collector comparisons`. Leave the existing `quiet` service running. Check both health indicators, recent timestamps in `data/quiet/results.json` and `data/quiet-comparisons/report/results.json`, and the groups under **Practice recipes**. An incomplete first round has no new purchases. To roll back the comparisons, stop only `comparisons`, retain its ledger, and restore the previous image and manifest for the collector. Verify the original accounts and prices are current.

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

## Day-to-Day Management (`kalshi-lab`)

- `kalshi-lab status` — container health & disk growth
- `kalshi-lab logs collector` — follow live collector logs
- `kalshi-lab set-domain btc-odds.example.com` — enable Let's Encrypt HTTPS once DNS points to the VM
- `kalshi-lab set-kalshi-key` — install a read-only Kalshi API key (`/srv/kalshi-btc-lab/keys/kalshi_readonly.pem`) for WebSocket order-book deltas & BRTI
- `kalshi-lab replay` — run Phase B L2 replay in CLI
- `kalshi-lab reset-password` — change dashboard username and/or password
- `kalshi-lab update` — pull latest code from GitHub, rebuild, and restart
- `kalshi-lab stop` / `kalshi-lab start`
