"""Tests for per-market Parquet partitioning, closed-window raw gzip rotation, and open-market caching."""

import asyncio
from datetime import timedelta
import gzip
import json
from pathlib import Path

import httpx

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors.kalshi_http import KalshiPublicClient
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso, utc_now


def test_raw_event_writer_compress_market_raw_files_is_lossless_and_idempotent(tmp_path: Path) -> None:
    raw = RawEventWriter(tmp_path / "raw", "sess-1")
    t_old = "KXBTC15M-26DEC011800-00"
    t_live = "KXBTC15M-26DEC011815-15"

    raw.append(stream="orderbook_rest", ticker=t_old, payload={"seq": 1}, received_at_utc="2026-12-01T22:50:00Z")
    raw.append(stream="orderbook_rest", ticker=t_old, payload={"seq": 2}, received_at_utc="2026-12-01T22:50:02Z")
    raw.append(stream="orderbook_rest", ticker=t_live, payload={"seq": 3}, received_at_utc="2026-12-01T23:01:00Z")

    compressed = raw.compress_market_raw_files(t_old)
    assert compressed == [f"date=2026-12-01/market={t_old}/orderbook_rest.jsonl.gz"]
    old_jsonl = tmp_path / "raw" / "date=2026-12-01" / f"market={t_old}" / "orderbook_rest.jsonl"
    old_gz = tmp_path / "raw" / "date=2026-12-01" / f"market={t_old}" / "orderbook_rest.jsonl.gz"
    assert not old_jsonl.exists()
    assert old_gz.exists()

    # Appending another late line and re-compressing merges cleanly without losing lines 1-2
    raw.append(stream="orderbook_rest", ticker=t_old, payload={"seq": 4}, received_at_utc="2026-12-01T22:59:59Z")
    raw.compress_market_raw_files(t_old)
    with gzip.open(old_gz, "rt", encoding="utf-8") as handle:
        seqs = [json.loads(line)["seq"] for line in handle]
    assert seqs == [1, 2, 4]

    # Live ticker raw file stays untouched
    live_jsonl = tmp_path / "raw" / "date=2026-12-01" / f"market={t_live}" / "orderbook_rest.jsonl"
    assert live_jsonl.exists()


def test_per_market_parquet_export_and_open_market_discovery_cache(tmp_path: Path) -> None:
    now = utc_now()
    old_ticker = "KXBTC15M-26DEC011700-00"
    live_ticker = "KXBTC15M-26DEC011800-00"
    open_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal open_calls
        path = request.url.path
        if path == "/trade-api/v2/series/KXBTC15M":
            return httpx.Response(200, json={"series": {"ticker": "KXBTC15M", "fee_multiplier": 1}})
        if path == "/trade-api/v2/markets":
            if request.url.params.get("status") == "settled":
                return httpx.Response(200, json={"markets": []})
            open_calls += 1
            return httpx.Response(
                200,
                json={
                    "markets": [
                        {
                            "ticker": live_ticker,
                            "status": "active",
                            "open_time": utc_iso(now - timedelta(minutes=2)),
                            "close_time": utc_iso(now + timedelta(minutes=13)),
                            "floor_strike": 60000.0,
                            "strike_type": "greater_or_equal",
                        }
                    ]
                },
            )
        if path == f"/trade-api/v2/markets/{live_ticker}/orderbook":
            return httpx.Response(
                200,
                json={"orderbook_fp": {"yes_dollars": [["0.5000", "200.00"]], "no_dollars": [["0.4900", "200.00"]]}},
            )
        if path == "/trade-api/v2/markets/trades":
            return httpx.Response(200, json={"trades": []})
        return httpx.Response(404, json={"error": "not found"})

    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "scale-sess")
    analytics = ParquetAnalytics(cfg.parquet_dir)

    # Seed one already-closed market with 1 observation
    store.upsert_markets(
        [
            {
                "ticker": old_ticker,
                "open_time": utc_iso(now - timedelta(minutes=30)),
                "close_time": utc_iso(now - timedelta(minutes=15)),
                "status": "settled",
                "result": "yes",
                "source_kind": "live_collector",
                "anomaly_flags_json": "[]",
            }
        ]
    )
    store.insert_book_observation(
        {
            "session_id": "scale-sess",
            "ticker": old_ticker,
            "source_mode": "rest_snapshot",
            "received_at_utc": utc_iso(now - timedelta(minutes=16)),
            "assembled_at_utc": utc_iso(now - timedelta(minutes=16)),
            "usable": True,
            "crossed_book": False,
            "degraded_gap_detected": False,
            "exchange_ts_available": False,
        }
    )

    async def _run() -> None:
        client = KalshiPublicClient(transport=httpx.MockTransport(handler))
        collector = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=analytics,
            session_id="scale-sess",
            client=client,
        )
        try:
            await collector.poll_once()
            await collector.poll_once()
        finally:
            await client.aclose()

    try:
        asyncio.run(_run())
        # Second poll within 15s reuses cached open markets
        assert open_calls == 1
        assert store.get_db_stats()["book_observations_total"] == 3
        if analytics.last_status["pyarrow_available"]:
            books_dir = cfg.parquet_dir / "books_by_market"
            assert (books_dir / f"{old_ticker}.parquet").exists()
            assert (books_dir / f"{live_ticker}.parquet").exists()
            assert old_ticker in analytics._finalized_tickers
            assert analytics.last_status["duckdb_verified_row_counts"]["books_by_market/*.parquet"] == 2
    finally:
        store.close()
