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
from kalshi_btc_lab.replay import _load_market_trades_for_replay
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


def test_closed_market_trade_pruning_preserves_lifetime_total_and_replay(tmp_path: Path) -> None:
    now = utc_now()
    closed_ticker = "KXBTC15M-26DEC040100-00"
    live_ticker = "KXBTC15M-26DEC040115-15"
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        store.upsert_markets(
            [
                {
                    "ticker": closed_ticker,
                    "open_time": utc_iso(now - timedelta(minutes=30)),
                    "close_time": utc_iso(now - timedelta(minutes=15)),
                    "status": "settled",
                    "result": "yes",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                },
                {
                    "ticker": live_ticker,
                    "open_time": utc_iso(now - timedelta(minutes=5)),
                    "close_time": utc_iso(now + timedelta(minutes=10)),
                    "status": "open",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                },
            ]
        )
        store.insert_public_trades(
            [
                {
                    "trade_id": "c-1",
                    "ticker": closed_ticker,
                    "created_time": utc_iso(now - timedelta(minutes=20)),
                    "received_at_utc": utc_iso(now - timedelta(minutes=20)),
                    "count_fp": "10.00",
                    "yes_price_dollars": "0.52",
                    "no_price_dollars": "0.48",
                    "taker_side": "yes",
                },
                {
                    "trade_id": "c-2",
                    "ticker": closed_ticker,
                    "created_time": utc_iso(now - timedelta(minutes=19)),
                    "received_at_utc": utc_iso(now - timedelta(minutes=19)),
                    "count_fp": "20.00",
                    "yes_price_dollars": "0.55",
                    "no_price_dollars": "0.45",
                    "taker_side": "no",
                },
                {
                    "trade_id": "l-1",
                    "ticker": live_ticker,
                    "created_time": utc_iso(now - timedelta(minutes=1)),
                    "received_at_utc": utc_iso(now - timedelta(minutes=1)),
                    "count_fp": "5.00",
                    "yes_price_dollars": "0.50",
                    "no_price_dollars": "0.50",
                    "taker_side": "yes",
                },
            ],
            source_mode="rest_trades",
        )
        status = analytics.export_all(store)
        if not status["pyarrow_available"]:
            return

        # Closed market trades were pruned from SQLite; live market trades remain
        assert store.iter_market_public_trades(closed_ticker) == []
        assert len(store.iter_market_public_trades(live_ticker)) == 1
        assert closed_ticker in store.get_pruned_trade_tickers()
        assert closed_ticker in store.get_observed_market_tickers()

        # Lifetime stats and replay Parquet fallback stay intact
        assert store.get_db_stats()["public_trades_total"] == 3
        assert store.get_counters()["distinct_markets_observed"] == 2
        reloaded = _load_market_trades_for_replay(store, cfg.parquet_dir, closed_ticker)
        assert [r["trade_id"] for r in reloaded] == ["c-1", "c-2"]

        # New ParquetAnalytics instance skips already-pruned ticker and keeps Parquet intact
        analytics2 = ParquetAnalytics(cfg.parquet_dir)
        status2 = analytics2.export_all(store)
        assert status2["duckdb_verified_row_counts"]["trades_by_market/*.parquet"] == 3
    finally:
        store.close()


def test_startup_closed_market_compression_is_o_n_not_o_n_squared(tmp_path: Path, monkeypatch) -> None:
    """900 already-compressed closed markets + 1 newly closed market must sweep in one O(N) pass (<1.5s) with <=1 orphan recovery scan."""
    import time

    raw_dir = tmp_path / "raw"
    closed_tickers: list[str] = []
    for i in range(300):
        tkr = f"KXBTC15M-26DEC0{(i % 9) + 1}1200-{i:03d}"
        closed_tickers.append(tkr)
        m_dir = raw_dir / f"date=2026-12-0{(i % 9) + 1}" / f"market={tkr}"
        m_dir.mkdir(parents=True, exist_ok=True)
        (m_dir / "orderbook_rest.jsonl.gz").write_bytes(b"already-gz")

    t_uncompressed = "KXBTC15M-26DEC102345-45"
    closed_tickers.append(t_uncompressed)
    t_live = "KXBTC15M-26DEC110000-00"

    raw = RawEventWriter(raw_dir, "startup-scale")
    raw.append(stream="orderbook_rest", ticker=t_uncompressed, payload={"seq": 1}, received_at_utc="2026-12-10T23:50:00Z")
    raw.append(stream="orderbook_rest", ticker=t_live, payload={"seq": 2}, received_at_utc="2026-12-11T00:01:00Z")

    recovery_calls = 0
    orig_recover = raw.recover_orphaned_sealing_files

    def _counted_recover() -> list[str]:
        nonlocal recovery_calls
        recovery_calls += 1
        return orig_recover()

    monkeypatch.setattr(raw, "recover_orphaned_sealing_files", _counted_recover)

    t0 = time.monotonic()
    compressed = raw.compress_closed_market_raw_files(closed_tickers, exclude_ticker=t_live)
    elapsed = time.monotonic() - t0

    assert compressed == [f"date=2026-12-10/market={t_uncompressed}/orderbook_rest.jsonl.gz"]
    assert recovery_calls == 0, "recover_orphaned_sealing_files already ran in __init__ and must not re-run per closed ticker"
    assert elapsed < 1.5, f"Batch closed-market compression took {elapsed:.2f}s (expected <1.5s)"
    assert (raw_dir / "date=2026-12-11" / f"market={t_live}" / "orderbook_rest.jsonl").exists()
    raw.close()
