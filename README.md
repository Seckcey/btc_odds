# Apex Odds — Kalshi `KXBTC15M` Research Lab

Isolated read-only data collector, historical audit store, Phase D `BRTI` `[T-60s, T)` fair-value settlement engine, and **Apex Odds** health/research console for Kalshi `KXBTC15M` 15-minute Bitcoin binary contracts.

## Apex Odds Web Console & Security

- **Plain-English "At a Glance" Dashboard**: Branded **Apex Odds — Kalshi KXBTC15M Research Lab** with multi-size favicons and PWA manifest (`/static/site.webmanifest`), presenting a 4-card plain-English overview above a collapsible engineering and audit telemetry drawer:
  1. **Live Feeds & Current Round** — REST/WebSocket/`BRTI` health, active strike, and round countdown.
  2. **What the Bot Is Doing & Why** — plain-English decision translator paired with a **Final-Minute Settlement Lock** 60-tick progress meter.
  3. **Practice Money Scorecard** — simulated cash, realized P&L, and `$0` real-money-at-risk lock.
  4. **30-Day Proof & Safety Brake** — 30-distinct-UTC-day calendar tracker and 3-loss-in-first-100 harm-stop brake.
- **Hardened HTTP & Auth**: Strict `Content-Security-Policy` (`default-src 'self'`, zero `'unsafe-inline'`), `scrypt`-verified login, HMAC-SHA256-hashed `HttpOnly` session cookies, per-session CSRF tokens, IP lockout rate limiting, and `DynamicTrustedProxyMiddleware` (`TRUSTED_PROXY` + `TRUSTED_PROXY_COUNT`) for lazy reverse-proxy DNS resolution (e.g. Docker `caddy`).

## Empirical Phase A–C Findings & Phase D (`exp_004`) Fair-Value Engine

- **Phases A–C (L2 Friction Proof)**: Replay and walk-forward studies across live recorded `KXBTC15M` L2 order-book windows proved that naive mid-price scalping with a `+3%` net early-exit target loses after Kalshi's quadratic taker fee (`0.07 * mult * C * P * (1 - P)` rounded up to `$0.000001` plus the per-order balance-precision rounding accumulator on both entry and early exit). By contrast, holding a contract to terminal expiration incurs **$0.00 settlement exit fee**.
- **Empirically Reconciled Settlement Rule**: Verified directly against `40/40` audited official `KXBTC15M` settlements (`$0.00` error) that contracts settle on the 60-second simple average of 1-second CF Benchmarks `BRTI` ticks over the half-open window `[T - 60s, T)`.
- **Phase D Shadow Experiment (`exp_004_brti_fair_value_settlement_hold`)**: Registered in `src/kalshi_btc_lab/fair_value.py`, `src/kalshi_btc_lab/coordinator.py`, and `research/kalshi_research/FAIR_VALUE_SETTLEMENT_PROTOCOL.md`:
  - **Final-Minute WS-Only Gate**: Evaluates strictly inside the final 60 seconds (`15 <= k <= 57` locked 1-second `BRTI` ticks in `FAIR_VALUE_SETTLEMENT_POLICY`, `seconds_to_close` in `[max(2.5s, latency + 2.0s), 46.0s]`) using live authenticated WebSocket L2 (`ws_stream` only, no REST fallback) and 1-second `BRTI` ticks.
  - **Fail-Closed Guards**: Requires dynamically confirmed series `fee_multiplier` via `GET /series/KXBTC15M` (failing closed if unconfirmed or `> 10x`), weekday US macro announcement blackout windows (`08:25–08:35`, `09:55–10:05`, `13:55–14:40 ET` for CPI, FOMC, NFP, etc.), and 1s/5s `BRTI` jump-shock filters.
  - **Fair-Value Bounds & Hold-by-Default**: Computes conservative dual-horizon Student-$t_3$ / Gaussian fair-value bounds (`p_lo` / `p_hi`) over the remaining `60 - k` unlocked ticks; requires ask inside `$0.5500–$0.9850` (`spread <= $0.0060`) with conservative net edge `p_lo - c >= 0.40%` (`0.0040`), holds toward `$0`-fee settlement by default, and opportunistically exits early via `IOC` only when live net bid proceeds exceed `p_hi + 0.0020`.
  - **Harm-Stop & Anytime-Valid Gate**: Enforces a durable SQLite **3-loss-in-first-100-completions** safety latch (`experiment_safety_latches`) and a **30-distinct-UTC-day** anytime-valid supermartingale / e-process / Ville mixture qualification gate (`<= 20%` single-day episode share, `+1`-loss catastrophe survival), with `auto_promote_live = False` permanently enforced.

## Scope, Storage & Safety Invariants

- **Market scope**: `KXBTC15M` only (hard-enforced in `LabConfig` and `allowed_kalshi_url`).
- **Feed boundary**: Kalshi public REST + optional authenticated Kalshi WebSockets (`orderbook_delta`, `trade`, `cfbenchmarks_value:BRTI`). Outside exchanges and cross-venue signals are disabled and blocked.
- **Execution mode**: Strictly `paper_readonly`. No live order submission, portfolio mutation, deposit, or withdrawal endpoints exist or are permitted.
- **Exact economics**: `Decimal` arithmetic (`$0.0001` direct precision, `$0.000001` fee precision, dynamic `price_ranges`, per-order fee rounding accumulator, depth-walking liquidation checks).
- **Bounded Storage & Verified Archival**: Per-market SHA-256-manifested Zstd Parquet archival (`books_by_market/`, `trades_by_market/`) and 6-hour hot / paged `brti_by_date/` Parquet archival (`~78 MB/day` compressed trade Parquet, `~150 MB/day` gzipped raw JSONL), paired with bounded 12-hour hot SQLite `seen_trade_receipts` retention and on-demand cold Parquet deduplication so SQLite stays compact (~200–350 MB steady state instead of unbounded growth).
- **Sample separation**: Model evaluations, submitted paper orders, fills, contracts, completed episodes, and distinct markets are tracked in separate counters.

## Local Verification (Python 3.12+)

```bash
export PYTHONPATH=src
python -m pytest -v
python -m kalshi_btc_lab.cli friction-report
```

## Container Deployment

`compose.yaml` parameterizes host paths via `.env` interpolation variables (`KALSHI_DATA_ROOT`, `KALSHI_RESEARCH_ROOT`, `KALSHI_ENV_FILE`, `KALSHI_BIND_ADDR`).

```bash
# Build and run in background
docker compose -p kalshi-btc-lab build
docker compose -p kalshi-btc-lab up -d

# Check status and logs
docker compose -p kalshi-btc-lab ps
docker compose -p kalshi-btc-lab logs -f --tail=100

# Run verification tests inside the container image
docker compose -p kalshi-btc-lab run --rm --no-deps collector pytest -v -o cache_dir=/tmp/pytest_cache

# Restart / stop
docker compose -p kalshi-btc-lab restart
docker compose -p kalshi-btc-lab down
```

### SSH Tunnel for Local Loopback Inspection

```bash
ssh -N -L 14415:127.0.0.1:14415 <user>@<server-host>
```

Then open `http://127.0.0.1:14415/`.

### Backup Persistent State

```bash
tar -czf ~/kalshi-btc-lab-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  "${KALSHI_DATA_ROOT}/raw" \
  "${KALSHI_DATA_ROOT}/state" \
  "${KALSHI_DATA_ROOT}/parquet"
```
