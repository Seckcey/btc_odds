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
from .collectors.archive_store import CollectorStore
from .collectors.public_poller import PublicRestCollector
from .collectors.ws_adapter import WEBSOCKETS_AVAILABLE, KalshiWebSocketAdapter
from .config import LabConfig
from .coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
from .economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, net_buy_cost, net_sell_proceeds
from .importer import import_research_package
from .replay import run_recorded_l2_replay
from .storage import OperationalStore, RawEventWriter
from .walk_forward import run_walk_forward_study
from .web import DynamicTrustedProxyMiddleware, create_app
from .ws_replay import (
    ReadOnlyReplayStore,
    ReplayArchiveError,
    atomic_write_replay_output,
    run_ws_brti_replay_study,
    validate_replay_env_and_params,
    validate_ws_replay_output_path,
)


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
    store = CollectorStore(config.db_path)
    raw = RawEventWriter(config.raw_dir, session_id)
    analytics = ParquetAnalytics(config.parquet_dir)
    store.start_session(session_id, config.execution_mode, "public_rest", config.to_public_dict())
    coordinator = StrategyCoordinator(store=store, balance_precision=config.balance_precision)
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
        raw.close()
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
    store = CollectorStore(config.db_path)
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
    enable_fair_value = bool(config.credentials_configured and config.ws_enable_brti and WEBSOCKETS_AVAILABLE)
    active_policy = FAIR_VALUE_SETTLEMENT_POLICY if enable_fair_value else None
    coordinator = StrategyCoordinator(
        store=store,
        policy=active_policy,
        balance_precision=config.balance_precision,
        require_confirmed_fee_multiplier=enable_fair_value,
    )
    collector_holder: dict[str, PublicRestCollector] = {}
    ws_adapter = KalshiWebSocketAdapter(
        config=config,
        store=store,
        raw_writer=raw,
        session_id=session_id,
        coordinator=coordinator,
        get_active_market_meta=lambda: collector_holder["c"].live_market if "c" in collector_holder else None,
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
    collector_holder["c"] = collector

    stop_event = asyncio.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}

    def _collector_thread() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder["loop"] = loop

        async def _runner() -> None:
            tasks = [asyncio.create_task(collector.run_forever(stop_event))]
            if config.credentials_configured:
                tasks.append(asyncio.create_task(ws_adapter.run(stop_event, lambda: collector.live_ticker)))
            await asyncio.gather(*tasks)

        try:
            loop.run_until_complete(_runner())
        finally:
            try:
                loop.run_until_complete(loop.shutdown_default_executor())
            except Exception:
                pass
            loop.close()

    worker = threading.Thread(target=_collector_thread, name="kalshi-collector", daemon=True)
    worker.start()

    use_dynamic_proxy = config.trusted_proxy_count > 0 and bool((config.trusted_proxy or "caddy").strip())
    app = create_app(
        config=config,
        store=store,
        parquet_analytics=analytics,
        collector=collector,
        ws_adapter=ws_adapter,
        coordinator=coordinator,
        proxy_normalized_by_server=use_dynamic_proxy,
    )
    if use_dynamic_proxy:
        app.wsgi_app = DynamicTrustedProxyMiddleware(  # type: ignore[method-assign]
            app.wsgi_app,
            trusted_proxy=(config.trusted_proxy or "caddy").strip(),
            trusted_proxy_count=config.trusted_proxy_count,
            trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
        )

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down cleanly...", signum)
        loop = loop_holder.get("loop")
        if loop and loop.is_running():
            loop.call_soon_threadsafe(stop_event.set)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info(
        "Serving dashboard on http://%s:%s (mode=%s, trusted_proxy=%s, proxy_hops=%d)",
        config.http_host,
        config.http_port,
        config.execution_mode,
        (config.trusted_proxy or "caddy").strip() if use_dynamic_proxy else None,
        config.trusted_proxy_count,
    )
    waitress_kwargs: dict[str, object] = {
        "host": config.http_host,
        "port": config.http_port,
        "threads": 4,
    }
    if use_dynamic_proxy:
        # DynamicTrustedProxyMiddleware invokes Waitress proxy_headers_middleware(clear_untrusted=True) per request
        # with lazy DNS resolution so `caddy` starting AFTER `collector` passes /healthz is still trusted cleanly.
        waitress_kwargs["clear_untrusted_proxy_headers"] = False

    # CPU-heavy replay and calibration share this interpreter with the price
    # socket. Shorter slices limit the delay when the socket wakes after I/O.
    previous_interval = sys.getswitchinterval()
    try:
        if config.credentials_configured:
            sys.setswitchinterval(min(previous_interval, 0.0001))
        waitress_serve(app, **waitress_kwargs)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        sys.setswitchinterval(previous_interval)
        loop = loop_holder.get("loop")
        if loop and loop.is_running():
            loop.call_soon_threadsafe(stop_event.set)
        worker.join(timeout=30.0)
        if worker.is_alive():
            logger.warning("Collector worker still draining background tasks after 30s; waiting up to 30s more before closing SQLite")
            worker.join(timeout=30.0)
        raw.close()
        if not worker.is_alive():
            store.end_session(session_id, "stopped")
            store.close()
        else:
            logger.error("Collector worker did not exit within 60s; skipping store.close() so active thread does not corrupt SQLite")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kalshi KXBTC15M Research Lab CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="Run continuous collector + health/telemetry dashboard")
    sub.add_parser("site", help="Run the Paper website on its own, without the collector or a Kalshi key")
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
    wsr = sub.add_parser("ws-replay", help="Run receipt-ordered WebSocket L2 + 1s BRTI replay and single-variable study")
    wsr.add_argument("--data-dir", default=None, help="Optional data directory override (defaults to DATA_DIR or ./var)")
    wsr.add_argument("--since-utc", default=None, help="Optional ISO-8601 UTC lower bound on market close_time")
    wsr.add_argument("--until-utc", default=None, help="Optional ISO-8601 UTC upper bound on market close_time")
    wsr.add_argument("--latency-ms", type=int, default=250, help="Simulated execution latency in milliseconds")
    wsr.add_argument("--depth-haircut", default="1.0", help="Fraction of displayed L2 depth available in (0, 1]")
    wsr.add_argument("--eval-interval-ms", type=int, default=250, help="Minimum evaluation interval for L2 deltas in ms")
    wsr.add_argument("--output", default=None, help="Optional file path to write JSON report")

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
    if args.command == "ws-replay":
        import os
        from pathlib import Path
        import sqlite3

        try:
            _, _, lat_ms, haircut_dec, eval_ms, bal_prec = validate_replay_env_and_params(
                since_utc=args.since_utc,
                until_utc=args.until_utc,
                execution_latency_ms=args.latency_ms,
                depth_haircut_fraction=args.depth_haircut,
                eval_min_interval_ms=args.eval_interval_ms,
                balance_precision=os.environ.get("BALANCE_PRECISION", "0.0001"),
            )

            data_root = Path(args.data_dir or os.environ.get("DATA_DIR", "var")).resolve()
            db_path = data_root / "state" / "kalshi_lab.sqlite3"
            raw_dir = data_root / "raw"
            out_p: Path | None = None
            if args.output:
                out_p = validate_ws_replay_output_path(
                    Path(args.output),
                    data_root=data_root,
                    db_path=db_path,
                    raw_dir=raw_dir,
                )

            ro_store = ReadOnlyReplayStore(db_path)
        except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 2

        try:
            report = run_ws_brti_replay_study(
                store=ro_store,
                raw_dir=raw_dir,
                since_utc=args.since_utc,
                until_utc=args.until_utc,
                execution_latency_ms=lat_ms,
                depth_haircut_fraction=haircut_dec,
                eval_min_interval_ms=eval_ms,
                balance_precision=bal_prec,
            )
            rendered = json.dumps(report, indent=2)
            if out_p is not None:
                atomic_write_replay_output(out_p, rendered + "\n")
            else:
                print(rendered)
            return 0
        except ReplayArchiveError as exc:
            print(json.dumps(exc.to_dict()), file=sys.stderr)
            return 2
        except (ValueError, sqlite3.Error, OSError) as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 2
        finally:
            ro_store.close()

    config = LabConfig.from_env()

    if args.command == "serve":
        return cmd_serve(config)
    if args.command == "site":
        from .site.serve import main as serve_site

        serve_site(config)
        return 0
    if args.command == "import-package":
        return cmd_import_package(config, force=args.force)
    if args.command == "collect-once":
        return cmd_collect_once(config)
    if args.command == "friction-report":
        return cmd_friction_report(Decimal(args.contracts))
    if args.command == "run-replay":
        store = OperationalStore(config.db_path)
        try:
            summary = run_recorded_l2_replay(
                store=store,
                raw_dir=config.raw_dir,
                cache_dir=config.parquet_dir,
                balance_precision=config.balance_precision,
            )
            print(json.dumps(summary, indent=2))
            return 0
        finally:
            store.close()
    if args.command == "walk-forward-study":
        store = OperationalStore(config.db_path)
        try:
            wf = run_walk_forward_study(
                store=store,
                raw_dir=config.raw_dir,
                cache_dir=config.parquet_dir,
                balance_precision=config.balance_precision,
            )
            wf.pop("analogue_records", None)
            print(json.dumps(wf, indent=2))
            return 0
        finally:
            store.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
