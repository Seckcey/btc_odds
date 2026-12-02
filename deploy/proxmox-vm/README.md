# Proxmox Ubuntu VM Deployment Guide (Public HTTPS + Auth)

## Recommended Proxmox VM Sizing

Based on measured 2-hour live production telemetry (`3,467` L2 book snapshots, `308,817` public trades, `~302 MiB` RAM steady state before partitioning):

| Resource | Minimum | Recommended | Notes |
| --- | --- | --- | --- |
| **OS** | Ubuntu Server 24.04 LTS | Ubuntu Server 24.04 LTS | Enable `qemu-guest-agent`; unattended security upgrades on |
| **vCPU Cores** | 2 vCPU | **4 vCPU** (`host` CPU type) | Keeps async collector/WebSockets + Caddy TLS isolated from DuckDB/replay queries |
| **RAM** | 4 GB | **8 GB** | ~300–500 MB steady state for collector + Caddy; headroom for multi-month DuckDB & replay |
| **Storage** | 128 GB SSD | **250 GB SSD/NVMe** | VirtIO SCSI with `Discard` + `SSD emulation`; covers 6–8 months of gzipped raw JSONL (`~150 MB/day`) + Parquet + SQLite WAL + future WebSocket BRTI/L2 deltas + backups |
| **Network** | VirtIO NIC | VirtIO NIC | Allow inbound `22/tcp` (restrict to admin/Tailscale IP if possible), `80/tcp`, `443/tcp`, `443/udp` |

## Security Architecture

- `collector` binds **only** inside an internal Docker bridge network (`expose: 8000`), never directly to the host NIC.
- `caddy` terminates automatic Let's Encrypt HTTPS on `80`/`443` and proxies to `collector:8000` with `TRUSTED_PROXY_COUNT=1` and `COOKIE_SECURE=true`.
- Every dashboard and `/api/*` endpoint (except minimal `GET /healthz` returning `{"ok": true|false}`) requires a `scrypt`-verified login issuing a 256-bit HMAC-SHA256-hashed session cookie (`HttpOnly`, `SameSite=Lax`, `Secure`), per-session CSRF token on `POST` actions, strict `Content-Security-Policy` (no `unsafe-inline`), and rolling IP brute-force lockout (`8` failed attempts / 15 min -> HTTP `429`).

## Bootstrap Steps

1. Point an `A` (and optional `AAAA`) DNS record for your subdomain (e.g. `btc-odds.yourdomain.com`) to the Proxmox VM's public IP (or Cloudflare proxied/DNS-only).
2. SSH into the fresh Ubuntu 24.04 VM and run:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/Seckcey/btc_odds/main/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh -o bootstrap.sh
   chmod +x bootstrap.sh
   ./bootstrap.sh
   ```
   *(Review `bootstrap.sh` before running if cloning from a private repo; for a private repo, clone via SSH/PAT first and run `./deploy/proxmox-vm/bootstrap-ubuntu-vm.sh`.)*
3. Migrate existing collected data (`raw`, `state`, `parquet`, `research`) from your staging host before starting:
   ```bash
   # Stop staging collector briefly for a clean SQLite WAL checkpoint, then rsync:
   rsync -avz /path/to/old/data/{raw,state,parquet,research}/ /srv/kalshi-btc-lab/data/
   ```
4. Start the public HTTPS stack:
   ```bash
   cd /srv/kalshi-btc-lab/app/deploy/proxmox-vm
   docker compose -f compose.public.yaml up -d
   docker compose -f compose.public.yaml logs -f --tail=100
   ```
