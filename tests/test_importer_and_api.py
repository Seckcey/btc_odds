"""Verification tests for historical package import, anomaly preservation, and Flask API/dashboard."""

import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path

import httpx
import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.cli import main as cli_main
from kalshi_btc_lab.collectors.archive_store import CollectorStore
from kalshi_btc_lab.collectors.kalshi_http import KalshiPublicClient
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, CoordinatorPolicy, StrategyCoordinator
from kalshi_btc_lab.importer import import_research_package
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from kalshi_btc_lab.web import create_app


def test_historical_research_package_import_and_audit(tmp_path: Path) -> None:
    research_dir = Path(os.environ.get("RESEARCH_DIR") or "research/kalshi_research").resolve()
    if not (research_dir / "data" / "markets.jsonl.gz").exists():
        pytest.skip("Large research .gz datasets are gitignored in GitHub CI; full import runs locally and in container.")
    assert (research_dir / "PACKAGE_MANIFEST.json").exists()

    db_path = tmp_path / "state" / "lab.sqlite3"
    store = OperationalStore(db_path)
    analytics = ParquetAnalytics(tmp_path / "parquet")
    try:
        summary = import_research_package(research_dir, store, analytics)
        assert summary["status"] == "imported"
        assert summary["files_verified"] == 31
        assert summary["total_unique_settled_records"] == 33252
        assert summary["study_rows"] == 23087
        assert summary["expected_15m_slots"] == 23424
        assert summary["missing_grid_slots"] == 337
        assert summary["gap_runs"] == 35
        assert summary["anomaly_counts"]["missing_numeric_strike_or_expiration"] == 27
        assert summary["anomaly_counts"]["strike_scale_outlier"] == 2
        assert summary["anomaly_counts"]["comparator_result_mismatch"] == 1
        assert summary["minute_candle_markets"] == 664
        assert summary["minute_candles_in_window_imported"] == 9960
        assert summary["excluded_legacy_coinbase_rows"] == 3

        # Flagged anomaly record is preserved untouched (not silently rewritten)
        outlier = store.get_market("KXBTC15M-26APR131115-15")
        assert outlier is not None
        assert outlier["floor_strike_text"] == "7.243729"
        assert outlier["expiration_value_text"] == "71987.73"
        assert "strike_scale_outlier" in outlier["anomaly_flags"]

        # Re-import is cleanly idempotent
        second = import_research_package(research_dir, store, analytics)
        assert second["status"] == "already_imported"
    finally:
        store.close()


def test_flask_health_status_and_dashboard_endpoints(tmp_path: Path) -> None:
    cfg = LabConfig(
        data_dir=tmp_path / "data",
        research_dir=None,
        auth_enabled=False,
    )
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "test-sess")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    collector = PublicRestCollector(
        config=cfg,
        store=store,
        raw_writer=raw,
        parquet_analytics=analytics,
        session_id="test-sess",
    )
    collector.running = True
    collector.active_market = {
        "ticker": "KXBTC15M-26DEC081345-45",
        "title": "BTC 15m",
        "floor_strike": 47437.25,
        "strike_type": "greater_or_equal",
        "open_time": "2026-12-08T18:30:00Z",
        "close_time": "2026-12-08T18:45:00Z",
    }
    store.insert_brti_observation(
        {
            "index_id": "BRTI",
            "source_ts_ms": 1796754681000,
            "received_at_utc": utc_iso(),
            "value": "47480.25",
            "avg_60s_value": "47460.00000000",
            "avg_60s_window_size": 60,
            "final_15m_avg_value": None,
            "final_15m_window_size": None,
            "channel": "cfbenchmarks_value",
            "raw": {},
        }
    )
    try:
        app = create_app(
            config=cfg,
            store=store,
            parquet_analytics=analytics,
            collector=collector,
        )
        client = app.test_client()

        health = client.get("/healthz")
        assert health.status_code == 200
        h_json = health.get_json()
        assert h_json["ok"] is True
        assert h_json["execution_mode"] == "paper_readonly"
        assert h_json["series_ticker"] == "KXBTC15M"

        status = client.get("/api/status")
        assert status.status_code == 200
        s_json = status.get_json()
        assert s_json["config"]["display_timezone"] == "America/Los_Angeles"
        assert set(s_json["statistical_counters"].keys()) == {
            "model_evaluations",
            "orders_submitted",
            "fills_recorded",
            "contracts_traded",
            "completed_position_episodes",
            "distinct_markets_observed",
        }
        assert s_json["unavailable_or_pending"]["authenticated_websocket"]["state"] == "disabled_missing_credentials"
        brti_m = s_json["measured"]["latest_brti"]
        assert brti_m is not None
        assert brti_m["value"] == "47480.25"
        assert brti_m["vs_strike_dollars"] == 43.0
        assert brti_m["avg_60s_vs_strike_dollars"] == 22.75
        assert brti_m["currently_in_the_money"] == "YES"

        home = client.get("/")
        assert home.status_code == 200
        assert b"Kalshi KXBTC15M Research Lab" in home.data
        assert b"walk-forward-wrap" in home.data

        wf = client.get("/api/walk-forward")
        assert wf.status_code == 200
        wf_json = wf.get_json()
        assert "shadow_activation_gate" in wf_json
        assert "policies" in wf_json
        assert "zone_diagnostics" in wf_json
    finally:
        store.close()


@pytest.mark.parametrize("store_type,policy", [
    (OperationalStore, None), (CollectorStore, None), (CollectorStore, FAIR_VALUE_SETTLEMENT_POLICY)])
def test_public_collector_mocked_poll_cycle_and_trade_dedup(
    tmp_path: Path, store_type: type[OperationalStore], policy: CoordinatorPolicy | None
) -> None:
    now = utc_now()
    open_t = utc_iso(now - timedelta(minutes=3))
    close_t = utc_iso(now + timedelta(minutes=12))
    ticker = "KXBTC15M-26DEC011800-00"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/trade-api/v2/series/KXBTC15M":
            return httpx.Response(200, json={"series": {"ticker": "KXBTC15M", "fee_multiplier": 1}})
        if path == "/trade-api/v2/markets":
            if request.url.params.get("status") == "settled":
                return httpx.Response(200, json={"markets": []})
            return httpx.Response(
                200,
                json={
                    "markets": [
                        {
                            "ticker": ticker,
                            "status": "active",
                            "open_time": open_t,
                            "close_time": close_t,
                            "floor_strike": 60500.0,
                            "strike_type": "greater_or_equal",
                            "price_ranges": [
                                {"start": "0.0000", "end": "0.1000", "step": "0.0010"},
                                {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
                                {"start": "0.9000", "end": "1.0000", "step": "0.0010"},
                            ],
                        }
                    ]
                },
            )
        if path == f"/trade-api/v2/markets/{ticker}/orderbook":
            return httpx.Response(
                200,
                json={
                    "orderbook_fp": {
                        "yes_dollars": [["0.4900", "200.00"], ["0.5000", "250.00"]],
                        "no_dollars": [["0.4800", "150.00"], ["0.4900", "300.00"]],
                    }
                },
            )
        if path == "/trade-api/v2/markets/trades":
            return httpx.Response(
                200,
                json={
                    "trades": [
                        {
                            "trade_id": "t-1",
                            "ticker": ticker,
                            "created_time": open_t,
                            "count_fp": "12.00",
                            "yes_price_dollars": "0.5100",
                            "no_price_dollars": "0.4900",
                            "taker_side": "yes",
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = store_type(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "mock-sess")
    analytics = ParquetAnalytics(cfg.parquet_dir)

    async def _run() -> tuple[dict, dict, StrategyCoordinator]:
        client = KalshiPublicClient(transport=httpx.MockTransport(handler))
        coord = StrategyCoordinator(store=store, policy=policy)
        collector = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=analytics,
            session_id="mock-sess",
            client=client,
            coordinator=coord,
        )
        try:
            r1 = await collector.poll_once()
            r2 = await collector.poll_once()
            return r1, r2, coord
        finally:
            await client.aclose()

    try:
        r1, r2, coord = asyncio.run(_run())
        assert r1["active_ticker"] == ticker
        assert r1["book_usable"] is True
        assert r1["new_trades_inserted"] == 1
        assert r2["new_trades_inserted"] == 0
        # The fair-value strategy uses neither of the two old reports, so its recorder makes neither.
        assert (coord.calibration_summary is not None) == (policy is None)
        assert len(list(cfg.parquet_dir.glob("*_summary.json"))) == (2 if policy is None else 0)
        # The recorder's store archives a game after it has ended.
        assert (cfg.parquet_dir / f"trades_by_market/{ticker}.parquet").exists() == (store_type is OperationalStore)
        stats = store.get_db_stats()
        assert stats["book_observations_total"] == 2
        assert stats["public_trades_total"] == 1
        counters = store.get_counters()
        assert counters["distinct_markets_observed"] == 1
        raw_files = list(cfg.raw_dir.rglob("orderbook_rest.jsonl"))
        assert len(raw_files) == 1
        lines = raw_files[0].read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["market_floor_strike"] == 60500.0
    finally:
        store.close()

    os.environ["DATA_DIR"] = str(cfg.data_dir)
    os.environ["AUTH_ENABLED"] = "false"
    try:
        assert cli_main(["walk-forward-study"]) == 0
    finally:
        os.environ.pop("DATA_DIR", None)
        os.environ.pop("AUTH_ENABLED", None)
