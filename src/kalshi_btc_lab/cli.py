"""CLI entrypoints for Kalshi KXBTC15M research lab."""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
import getpass
import json
import logging
import secrets
import signal
import sys
import threading
import uuid

from waitress import serve as waitress_serve

from .analytics import ParquetAnalytics
from .auth import hash_password
from .collectors.public_poller import PublicRestCollector
from .collectors.ws_adapter import KalshiWebSocketAdapter
from .config import LabConfig
from .coordinator import StrategyCoordinator
from .economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, net_buy_cost, net_sell_proceeds
from .importer import import_research_package
from .replay import run_recorded_l2_replay
from .storage import OperationalStore, RawEventWriter
from .walk_forward import run_walk_forward_study
from .web import create_app


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def cmd_import_package(config: LabConfig, force: bool) -> int:
    if not config.research_dir or not config.research_dir.exists():
        print(json.dumps({"error": f"Research directory not found: {config.research_dir}"}), file=sys.stderr)
        return 2
    config.ensure_directories()
    store = OperationalStore(config.db_path)
    analytics = ParquetAnalytics(config.parquet_dir)
    try:
        summary = import_research_package(config.research_dir, store, analytics, force=force)
        print(json.dumps(summary, indent=2))
        return 0
    finally:
        store.close()


def cmd_collect_once(config: LabConfig) -> int:
    config.ensure_directories()
    session_id = f"once-{uuid.uuid4().hex[:12]}"
    store = OperationalStore(config.db_path)
    raw = RawEventWriter(config.raw_dir, session_id)
    analytics = ParquetAnalytics(config.parquet_dir)
    store.start_session(session_id, config.execution_mode, "public_rest", config.to_public_dict())
    coordinator = StrategyCoordinator(store=store)
    collector = PublicRestCollector(
        config=config,
        store=store,
        raw_writer=raw,
        parquet_analytics=analytics,
        session_id=session_id,
        coordinator=coordinator,
    )

    async def _run() -> dict:
        try:
            return await collector.poll_once()
        finally:
            await collector.client.aclose()

    try:
        res = asyncio.run(_run())
        store.end_session(session_id, "completed")
        print(json.dumps(res, indent=2))
        return 0 if res.get("book_usable") else 2
    finally:
        store.close()


def cmd_friction_report(contracts: Decimal) -> int:
    rows = []
    for price_str in ("0.2000", "0.4000", "0.5000", "0.5500", "0.6000", "0.8000", "0.9000", "0.9690"):
        price = Decimal(price_str)
        cost = net_buy_cost(price, contracts)
        target_bid = minimum_exit_grid_bid(cost, contracts, price_ranges=DEFAULT_TAPERED_PRICE_RANGES)
        target_proceeds = net_sell_proceeds(target_bid, contracts) if target_bid else None
        same_price_proceeds = net_sell_proceeds(price, contracts)
        rows.append(
            {
                "entry_price": price_str,
                "contracts": format(contracts, "f"),
                "all_in_cost_C_usd": format(cost, "f"),
                "required_103_cash_usd": format(cost * Decimal("1.03"), "f"),
                "first_qualifying_grid_bid": format(target_bid, "f") if target_bid else None,
                "net_proceeds_at_target_usd": format(target_proceeds, "f") if target_proceeds else None,
                "same_price_round_trip_roi": format((same_price_proceeds - cost) / cost, "f"),
            }
        )
    print(json.dumps({"series": "KXBTC15M", "contracts": format(contracts, "f"), "rows": rows}, indent=2))
    return 0


def cmd_serve(config: LabConfig) -> int:
    _setup_logging(config.log_level)
    logger = logging.getLogger("kalshi_btc_lab.serve")
    config.ensure_directories()

    session_id = f"srv-{uuid.uuid4().hex[:12]}"
    store = OperationalStore(config.db_path)
    raw = RawEventWriter(config.raw_dir, session_id)
    analytics = ParquetAnalytics(config.parquet_dir)

    if config.research_dir and (config.research_dir / "PACKAGE_MANIFEST.json").exists():
        logger.info("Importing/verifying research package from %s", config.research_dir)
        imp = import_research_package(config.research_dir, store, analytics)
        logger.info("Research import status: %s", imp.get("status"))
    else:
        logger.warning("Research directory not found at %s; running collector without historical import", config.research_dir)
        analytics.export_all(store)

    store.start_session(
        session_id,
        config.execution_mode,
        "public_rest+ws_if_configured",
        config.to_public_dict(),
    )
    coordinator = StrategyCoordinator(store=store)
    ws_adapter = KalshiWebSocketAdapter(
        config=config,
        store=store,
        raw_writer=raw,
        session_id=session_id,
    )
    collector = PublicRestCollector(
        config=config,
        store=store,
        raw_writer=raw,
        parquet_analytics=analytics,
        session_id=session_id,
        coordinator=coordinator,
        ws_adapter=ws_adapter,
    )

    stop_event = asyncio.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _collector_thread() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder["loop"] = loop

        async def _runner() -> None:
            tasks = [asyncio.create_task(collector.run_forever(stop_event))]
            if config.credentials_configured:
                tasks.append(asyncio.create_task(ws_adapter.run(stop_event, lambda: collector.active_ticker)))
            await asyncio.gather(*tasks)

        try:
            loop.run_until_complete(_runner())
        finally:
            loop.close()

    worker = threading.Thread(target=_collector_thread, name="kalshi-collector", daemon=True)
    worker.start()

    app = create_app(
        config=config,
        store=store,
        parquet_analytics=analytics,
        collector=collector,
        ws_adapter=ws_adapter,
        coordinator=coordinator,
    )

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down cleanly...", signum)
        loop = loop_holder.get("loop")
        if loop and loop.is_running():
            loop.call_soon_threadsafe(stop_event.set)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Serving dashboard on http://%s:%s (mode=%s)", config.http_host, config.http_port, config.execution_mode)
    try:
        waitress_serve(app, host=config.http_host, port=config.http_port, threads=4)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        loop = loop_holder.get("loop")
        if loop and loop.is_running():
            loop.call_soon_threadsafe(stop_event.set)
        worker.join(timeout=10.0)
        store.end_session(session_id, "stopped")
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kalshi KXBTC15M Research Lab CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run continuous collector + health/telemetry dashboard")
    imp = sub.add_parser("import-package", help="Verify and import Kalshi_Bitcoin_Research package")
    imp.add_argument("--force", action="store_true", help="Re-import even if already imported")
    sub.add_parser("collect-once", help="Execute a single public REST poll cycle")
    fric = sub.add_parser("friction-report", help="Print 3%% net target friction table")
    fric.add_argument("--contracts", default="100", help="Number of contracts")
    hp = sub.add_parser("hash-password", help="Generate scrypt password hash for DASHBOARD_PASSWORD_HASH")
    hp.add_argument("--stdin", action="store_true", help="Read plaintext password from stdin")
    sub.add_parser("generate-secret", help="Generate a 64-hex-char secret for DASHBOARD_SESSION_SECRET")
    sub.add_parser("run-replay", help="Run deterministic Phase B L2 replay on recorded settled markets")
    sub.add_parser("walk-forward-study", help="Run chronological 60/20/20 walk-forward & holdout L2 study")

    args = parser.parse_args(argv)
    if args.command == "hash-password":
        if args.stdin:
            pw = sys.stdin.read().rstrip("\r\n")
        else:
            pw1 = getpass.getpass("Dashboard password (min 12 chars): ")
            pw2 = getpass.getpass("Confirm password: ")
            if pw1 != pw2:
                print("Passwords do not match.", file=sys.stderr)
                return 2
            pw = pw1
        print(hash_password(pw))
        return 0
    if args.command == "generate-secret":
        print(secrets.token_hex(32))
        return 0

    config = LabConfig.from_env()

    if args.command == "serve":
        return cmd_serve(config)
    if args.command == "import-package":
        return cmd_import_package(config, force=args.force)
    if args.command == "collect-once":
        return cmd_collect_once(config)
    if args.command == "friction-report":
        return cmd_friction_report(Decimal(args.contracts))
    if args.command == "run-replay":
        store = OperationalStore(config.db_path)
        try:
            summary = run_recorded_l2_replay(store=store, raw_dir=config.raw_dir, cache_dir=config.parquet_dir)
            print(json.dumps(summary, indent=2))
            return 0
        finally:
            store.close()
    if args.command == "walk-forward-study":
        store = OperationalStore(config.db_path)
        try:
            wf = run_walk_forward_study(store=store, raw_dir=config.raw_dir, cache_dir=config.parquet_dir)
            wf.pop("analogue_records", None)
            print(json.dumps(wf, indent=2))
            return 0
        finally:
            store.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
