# Kalshi Bitcoin 15-Minute Research Lab (`KXBTC15M`)

Isolated read-only data collector, historical audit store, exact 3%-net friction engine, and health dashboard for Kalshi `KXBTC15M` binary event contracts.

## Scope & Safety Invariants

- **Market scope**: `KXBTC15M` only (hard-enforced in `LabConfig` and `allowed_kalshi_url`).
- **Feed boundary**: Kalshi public REST + optional authenticated Kalshi WebSockets (`orderbook_delta`, `trade`, `cfbenchmarks_value:BRTI`). Outside exchanges and cross-venue signals are disabled and blocked.
- **Execution mode**: Strictly `paper_readonly`. No live order submission, portfolio mutation, deposit, or withdrawal endpoints exist or are permitted.
- **Exact economics**: `Decimal` arithmetic (`$0.0001` direct precision, `$0.000001` fee precision, dynamic `price_ranges`, per-order fee rounding accumulator, depth-walking liquidation checks).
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
