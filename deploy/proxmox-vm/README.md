# Proxmox Ubuntu VM Deployment Guide (Public HTTPS + Auth)

## Recommended Proxmox VM Sizing

Based on measured 2-hour live production telemetry (`3,467` L2 book snapshots, `308,817` public trades, `~302 MiB` RAM steady state before partitioning, raw logs compressed down to `17 MB` across active + closed markets):

| Resource | Minimum | Recommended | Notes |
| --- | --- | --- | --- |
| **OS** | Ubuntu Server 24.04 LTS | **Ubuntu Server 24.04 LTS** | Enable `qemu-guest-agent`; unattended security upgrades on |
| **vCPU Cores** | 2 vCPU | **4 vCPU (`host` CPU type)** | Keeps async collector/WebSockets + Caddy TLS isolated from DuckDB/replay queries |
| **RAM** | 4 GB | **8 GB** | ~300–500 MB steady state for collector + Caddy; headroom for multi-month DuckDB & replay |
| **Storage** | 128 GB SSD | **250 GB SSD/NVMe** | VirtIO SCSI with `Discard` + `SSD emulation`; covers 6–8 months of gzipped raw JSONL (`~150 MB/day`) + Parquet + SQLite WAL + future WebSocket BRTI/L2 deltas + backups |
| **Network** | VirtIO NIC | **VirtIO NIC** | Allow inbound `22/tcp` (restrict to admin/VPN IP if possible), `80/tcp`, `443/tcp`, `443/udp` |

## Security Architecture

- `collector` binds **only** inside an internal Docker bridge network (`expose: 8000`), never directly to the host NIC.
- `caddy` terminates HTTPS on `80`/`443` (automatic Let's Encrypt when a domain is configured, or temporary `:443` `tls internal` until DNS is ready) and proxies to `collector:8000` with `TRUSTED_PROXY_COUNT=1` and `COOKIE_SECURE=true`.
- Every dashboard and `/api/*` endpoint (except minimal `GET /healthz` returning `{"ok": true|false}`) requires a `scrypt`-verified login issuing a 256-bit HMAC-SHA256-hashed session cookie (`HttpOnly`, `SameSite=Lax`, `Secure`), per-session CSRF token on `POST` actions, strict `Content-Security-Policy` (no `unsafe-inline`), and rolling IP brute-force lockout (`8` failed attempts / 15 min -> HTTP `429`).

## One-Command Bootstrap (Fresh Ubuntu 24.04 VM)

1. *(Optional before running)* Point an `A` (and optional `AAAA`) DNS record for your subdomain (e.g. `btc-odds.yourdomain.com`) to the Proxmox VM's public IP. You can also press **Enter** at the domain prompt for temporary IP-only HTTPS (`https://<VM-IP>/`) and attach a domain later via `kalshi-lab set-domain btc-odds.yourdomain.com`.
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

## Day-to-Day Management (`kalshi-lab`)

- `kalshi-lab status` — container health & disk growth
- `kalshi-lab logs collector` — follow live collector logs
- `kalshi-lab set-domain btc-odds.yourdomain.com` — enable Let's Encrypt HTTPS once DNS points to the VM
- `kalshi-lab set-kalshi-key` — install a read-only Kalshi API key (`/srv/kalshi-btc-lab/keys/kalshi_readonly.pem`) for WebSocket order-book deltas & BRTI
- `kalshi-lab replay` — run Phase B L2 replay in CLI
- `kalshi-lab reset-password` — change dashboard username and/or password
- `kalshi-lab update` — pull latest code from GitHub, rebuild, and restart
- `kalshi-lab stop` / `kalshi-lab start`
