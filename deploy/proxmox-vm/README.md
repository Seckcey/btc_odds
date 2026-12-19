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

Create `/srv/kalshi-btc-lab/data/quiet/prices` as UID 1000 before the upgrade. Both practice services use the same tested image. The networkless `quiet` service reads `raw` and `state` read-only. Its new database, price snapshot and dashboard summary belong in `data/quiet`. Keep the database on future releases. The original collector reads the summary through a read-only mount. Neither service has access to live trading keys.

Check free space on the mounted filesystem and measure daily growth. Full WebSocket capture can exceed 2 GB per day even after compression. Older storage estimates above may cover only a subset of the feeds. Preserve existing archives and allow for uncompressed open rounds and backups.

After loading the tested image, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps collector quiet`. Check service health, recent timestamps in `data/quiet/results.json`, and **Practice recipes**. The first partial round can show prices but will have no new purchases. For rollback, stop any real trading first, stop the quiet service and restore the earlier collector image and matching manifest. Keep both data directories intact.

## Day-to-Day Management (`kalshi-lab`)

- `kalshi-lab status` — container health & disk growth
- `kalshi-lab logs collector` — follow live collector logs
- `kalshi-lab set-domain btc-odds.example.com` — enable Let's Encrypt HTTPS once DNS points to the VM
- `kalshi-lab set-kalshi-key` — install a read-only Kalshi API key (`/srv/kalshi-btc-lab/keys/kalshi_readonly.pem`) for WebSocket order-book deltas & BRTI
- `kalshi-lab replay` — run Phase B L2 replay in CLI
- `kalshi-lab reset-password` — change dashboard username and/or password
- `kalshi-lab update` — pull latest code from GitHub, rebuild, and restart
- `kalshi-lab stop` / `kalshi-lab start`
