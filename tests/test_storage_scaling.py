"""Tests for per-market Parquet partitioning, closed-window raw gzip rotation, and open-market caching."""

import asyncio
from datetime import timedelta
import gzip
import json
from pathlib import Path
import threading

import httpx

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors.kalshi_http import KalshiPublicClient
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.replay import _load_market_trades_for_replay
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso, utc_now


def test_batched_recent_trades_match_original_rows_order_and_types(tmp_path):
    db = OperationalStore(tmp_path / "recent.sqlite3")
    try:
        ticker = "KXBTC15M-26DEC190015-15"
        start = utc_now()
        assert db.get_recent_trades(ticker, 200) == []
        db.insert_public_trades([
            dict(trade_id=f'test "{n}"', ticker=ticker if n % 11 else "other",
                 created_time=utc_iso(start + timedelta(seconds=n // 4)),
                 received_at_utc=utc_iso(start + timedelta(seconds=n)),
                 count_fp="3.00", yes_price_dollars=".1234", no_price_dollars=".8766",
                 taker_side="no" if n % 2 else None, taker_book_side="ask", is_block_trade=n % 3 == 1)
            for n in range(256)
        ])
        for limit in (0, 1, 25, 199, 200, 201):
            expected = [dict(row) for row in db._conn.execute(
                "SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time DESC LIMIT ?",
                (ticker, limit),
            )]
            actual = db.get_recent_trades(ticker, limit)
            assert actual == expected
            assert all(type(v["is_block_trade"]) is int and v["count_fp"] == "3.00" for v in actual)
        assert db.get_recent_trades("missing", 200) == []
        assert any(r["ticker"] == "other" for r in db.get_recent_trades(limit=200))
    finally:
        db.close()


def test_batch_reuses_guard_only_on_owning_thread(tmp_path, monkeypatch):
    from kalshi_btc_lab import storage

    raw = RawEventWriter(tmp_path / "raw", "batch")
    original = storage._shared_raw_seal_guard
    calls = []
    other_entered = threading.Event()
    completed = threading.Event()
    owner = threading.get_ident()

    def guard(path):
        calls.append(threading.get_ident())
        if calls[-1] != owner:
            other_entered.set()
        return original(path)

    def write(n):
        return raw.append(stream="test", ticker="test", payload={"n": n}, received_at_utc="2026-12-19T05:00:00Z")

    def outside():
        write(64)
        completed.set()

    monkeypatch.setattr(storage, "_shared_raw_seal_guard", guard)
    with raw.batch_guard():
        with raw.batch_guard():
            rel = write(0)
        other = threading.Thread(target=outside)
        other.start()
        assert other_entered.wait(3)
        for n in range(1, 64):
            write(n)
        assert not completed.is_set()
        assert calls.count(owner) == 2
    other.join(timeout=3)
    assert completed.is_set()
    try:
        with raw.batch_guard():
            write(65)
            raise RuntimeError("interrupted")
    except RuntimeError:
        pass
    write(66)
    assert calls.count(owner) == 4
    raw.close()
    assert [json.loads(line)["n"] for line in (raw.raw_dir / rel).read_text().splitlines()] == list(range(67))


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


def _ensure_pq_for_scaling_test(monkeypatch) -> None:
    """Use real pyarrow when installed (Linux CI / production); provide a streaming JSON-backed stub when absent on Windows."""
    import sys
    import types
    import kalshi_btc_lab.analytics as analytics_mod

    if analytics_mod.pq is not None:
        return

    class _Batch:
        def __init__(self, rows: list[dict]) -> None:
            self._rows = rows
            self.num_rows = len(rows)

        def to_pylist(self) -> list[dict]:
            return list(self._rows)

    class _ParquetFile:
        def __init__(self, src: Path) -> None:
            self._src = Path(src)

        def iter_batches(self, batch_size: int = 4096, columns: list[str] | None = None):
            with self._src.open("r", encoding="utf-8") as fh:
                batch: list[dict] = []
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if columns is not None:
                        row = {k: row.get(k) for k in columns}
                    batch.append(row)
                    if len(batch) >= batch_size:
                        yield _Batch(batch)
                        batch = []
                if batch:
                    yield _Batch(batch)

    pq_stub = types.ModuleType("pyarrow.parquet")
    pq_stub.ParquetFile = _ParquetFile  # type: ignore[attr-defined]
    pa_stub = types.ModuleType("pyarrow")
    pa_stub.parquet = pq_stub  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyarrow", pa_stub)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", pq_stub)


def _write_trade_partition_for_test(dest: Path, rows: list[dict]) -> None:
    import kalshi_btc_lab.analytics as analytics_mod

    dest.parent.mkdir(parents=True, exist_ok=True)
    if analytics_mod.pq is not None:
        analytics_mod._write_parquet_atomic(dest, rows, dataset_hint="trades")
    else:
        with dest.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def test_backfill_seen_trade_receipts_uses_bounded_o1_memory_across_cold_archive(tmp_path: Path, monkeypatch) -> None:
    """Backfilling 80,000 cold archived trades across 32 legacy pruned partitions must stay <2.5 MiB peak Python heap and adopt manifests."""
    import gc
    import tracemalloc

    _ensure_pq_for_scaling_test(monkeypatch)

    now = utc_now()
    cold_close_dt = now - timedelta(hours=24)
    cold_open_dt = cold_close_dt - timedelta(minutes=15)

    cfg = LabConfig(data_dir=tmp_path / "data_o1", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        n_partitions = 32
        rows_per_partition = 2500
        total_cold_rows = n_partitions * rows_per_partition

        markets_batch = []
        for p_idx in range(n_partitions):
            tkr = f"KXBTC15M-26DEC010000-{p_idx:03d}"
            markets_batch.append(
                {
                    "ticker": tkr,
                    "open_time": utc_iso(cold_open_dt),
                    "close_time": utc_iso(cold_close_dt),
                    "status": "finalized",
                    "result": "yes",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                }
            )
            part_rows = [
                {
                    "trade_id": f"cold-{p_idx:03d}-{r_idx:05d}",
                    "ticker": tkr,
                    "created_time": utc_iso(cold_open_dt + timedelta(seconds=r_idx % 800)),
                    "received_at_utc": utc_iso(cold_open_dt + timedelta(seconds=r_idx % 800)),
                    "count_fp": "10.00",
                    "yes_price_dollars": "0.5200",
                    "no_price_dollars": "0.4800",
                    "taker_side": "yes",
                }
                for r_idx in range(rows_per_partition)
            ]
            _write_trade_partition_for_test(
                cfg.parquet_dir / "trades_by_market" / f"{tkr}.parquet",
                part_rows,
            )

        live_tkr = "KXBTC15M-26DEC112345-45"
        markets_batch.append(
            {
                "ticker": live_tkr,
                "open_time": utc_iso(now - timedelta(minutes=5)),
                "close_time": utc_iso(now + timedelta(minutes=10)),
                "status": "active",
                "source_kind": "live_collector",
                "anomaly_flags_json": "[]",
            }
        )
        store.upsert_markets(markets_batch)
        store.insert_public_trades(
            [
                {
                    "trade_id": "hot-live-1",
                    "ticker": live_tkr,
                    "created_time": utc_iso(now - timedelta(minutes=1)),
                    "received_at_utc": utc_iso(now - timedelta(minutes=1)),
                    "count_fp": "5.00",
                    "yes_price_dollars": "0.5000",
                    "no_price_dollars": "0.5000",
                    "taker_side": "yes",
                }
            ]
        )

        # Simulate pre-manifest legacy pruned production state (all 32 cold tickers marked pruned, 0 manifest rows, 1 cold override receipt)
        first_cold_tkr = "KXBTC15M-26DEC010000-000"
        with store._lock:
            for p_idx in range(n_partitions):
                tkr = f"KXBTC15M-26DEC010000-{p_idx:03d}"
                store._conn.execute(
                    "INSERT INTO observed_markets (ticker, first_seen_utc, trades_exported_and_pruned) VALUES (?, ?, 1)",
                    (tkr, utc_iso(cold_open_dt)),
                )
            store._conn.execute(
                "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override) VALUES (?, ?, ?, 1)",
                ("cold-000-00000", first_cold_tkr, utc_iso(cold_open_dt - timedelta(seconds=1))),
            )
            store._conn.execute(
                "UPDATE system_counters SET value = ? WHERE counter_name = 'public_trades_total'",
                (total_cold_rows + 1,),
            )
            store._conn.commit()

        gc.collect()
        tracemalloc.start()
        try:
            store.backfill_seen_trade_receipts_from_parquet(cfg.parquet_dir, now_override=now, force=False)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak_bytes < 2_500_000, (
            f"Backfill retained O(N) Python memory ({peak_bytes:,} bytes peak for {total_cold_rows:,} cold rows); expected <2.5 MB O(1) streaming"
        )
        assert store._last_receipt_backfill_complete is True
        assert store.get_db_stats()["public_trades_total"] == total_cold_rows + 1
        assert store.get_parquet_manifest(f"trades_by_market/{first_cold_tkr}.parquet") is not None
        with store._lock:
            hot_receipt_rows = store._conn.execute(
                "SELECT trade_id, is_override FROM seen_trade_receipts ORDER BY trade_id"
            ).fetchall()
        assert [(str(r[0]), int(r[1])) for r in hot_receipt_rows] == [
            ("cold-000-00000", 1),
            ("hot-live-1", 0),
        ]
    finally:
        store.close()


def test_http_replay_and_walk_forward_endpoints_never_block_on_stale_cache_or_held_lock(tmp_path: Path) -> None:
    """Waitress HTTP endpoints /api/replay-summary and /api/walk-forward must respond immediately (<0.5s) even while background locks are held."""
    import threading
    import kalshi_btc_lab.replay as replay_mod
    import kalshi_btc_lab.walk_forward as wf_mod
    from kalshi_btc_lab.web import create_app

    cfg = LabConfig(data_dir=tmp_path / "data_http_nb", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    analytics = ParquetAnalytics(cfg.parquet_dir)
    app = create_app(config=cfg, store=store, parquet_analytics=analytics)

    locks_acquired = threading.Event()
    release_locks = threading.Event()

    def _hold_background_locks() -> None:
        with replay_mod._REPLAY_CACHE_LOCK, wf_mod._WF_CACHE_LOCK:
            locks_acquired.set()
            release_locks.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_background_locks, daemon=True)
    holder.start()
    assert locks_acquired.wait(timeout=1.0)
    spawned: list[threading.Thread] = []
    try:
        results: dict[str, dict] = {}

        def _fetch_both(tag: str) -> None:
            with app.test_client() as client:
                r_rep = client.get("/api/replay-summary")
                r_wf = client.get("/api/walk-forward")
                assert r_rep.status_code == 200
                assert r_wf.status_code == 200
                results[f"{tag}_rep"] = r_rep.get_json()
                results[f"{tag}_wf"] = r_wf.get_json()

        # 1. Cold start with no summary JSON files yet while background maintenance holds locks -> non-blocking warming_up response
        t1 = threading.Thread(target=_fetch_both, args=("cold",), daemon=True)
        spawned.append(t1)
        t1.start()
        t1.join(timeout=0.5)
        assert not t1.is_alive(), "/api/replay-summary or /api/walk-forward blocked on background cache lock!"
        assert results["cold_rep"]["warming_up"] is True
        assert results["cold_rep"]["protocols"] == []
        assert results["cold_wf"]["warming_up"] is True
        assert "shadow_activation_gate" in results["cold_wf"]
        assert "policies" in results["cold_wf"]
        assert "zone_diagnostics" in results["cold_wf"]

        # 2. Stale (>600s old) summary JSON files exist on disk while background maintenance holds locks -> serve stale cache immediately
        stale_ts = utc_iso(utc_now() - timedelta(hours=2))
        (cfg.parquet_dir / "replay_summary.json").write_text(
            json.dumps(
                {
                    "generated_at_utc": stale_ts,
                    "engine_version": replay_mod.REPLAY_ENGINE_VERSION,
                    "settled_l2_markets_available": 42,
                    "protocols": [{"protocol": "baseline", "completed_trades": 3}],
                }
            ),
            encoding="utf-8",
        )
        (cfg.parquet_dir / "walk_forward_summary.json").write_text(
            json.dumps(
                {
                    "generated_at_utc": stale_ts,
                    "engine_version": wf_mod.WALK_FORWARD_ENGINE_VERSION,
                    "balance_precision": str(cfg.balance_precision),
                    "total_settled_l2_markets": 42,
                    "splits": {},
                    "shadow_activation_gate": {"passed": False, "reason": "cached"},
                    "policies": {},
                    "zone_diagnostics": [],
                }
            ),
            encoding="utf-8",
        )
        t2 = threading.Thread(target=_fetch_both, args=("stale",), daemon=True)
        spawned.append(t2)
        t2.start()
        t2.join(timeout=0.5)
        assert not t2.is_alive(), "Stale cached /api/replay-summary or /api/walk-forward blocked on background cache lock!"
        assert results["stale_rep"]["settled_l2_markets_available"] == 42
        assert results["stale_rep"]["stale"] is True
        assert results["stale_wf"]["total_settled_l2_markets"] == 42
        assert results["stale_wf"]["stale"] is True
    finally:
        release_locks.set()
        holder.join(timeout=2.0)
        for th in spawned:
            th.join(timeout=2.0)
        store.close()


def test_ws_high_rate_burst_batches_trades_stays_realtime_and_yields_to_poller(tmp_path: Path, monkeypatch) -> None:
    """A 300-frame 250-level WS burst with 400 historical books must batch SQLite trade commits, yield to sibling tasks, and keep BRTI fresh."""
    import time
    import kalshi_btc_lab.collectors.ws_adapter as ws_mod
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.orderbook import OrderBookState

    now_dt = utc_now()
    now_ms = int(now_dt.timestamp() * 1000)
    ticker = "KXBTC15M-26DEC111330-30"
    mkt_meta = {
        "ticker": ticker,
        "open_time": utc_iso(now_dt - timedelta(minutes=8)),
        "close_time": utc_iso(now_dt + timedelta(minutes=7)),
        "floor_strike": 46850.73,
        "strike_type": "greater_or_equal",
    }

    key_file = tmp_path / "dummy_ro.pem"
    key_file.write_text("dummy-test-key", encoding="utf-8")
    cfg = LabConfig(
        data_dir=tmp_path / "data_ws_burst",
        research_dir=None,
        auth_enabled=False,
        kalshi_api_key_id="ro-key-id",
        kalshi_private_key_path=key_file,
    )
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-burst-sess")
    try:
        store.upsert_markets([{**mkt_meta, "status": "active", "source_kind": "live_collector", "anomaly_flags_json": "[]"}])
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")

        # Seed 400 historical 250-level books in coordinator._book_history to reproduce minute-8 feature load
        yes_lvls = [[f"{0.0100 + i * 0.0035:.4f}", "50.00"] for i in range(125)]
        no_lvls = [[f"{0.0100 + i * 0.0035:.4f}", "50.00"] for i in range(125)]
        seed_bk = OrderBookState(ticker=ticker)
        seed_bk.apply_ws_snapshot(
            {"market_ticker": ticker, "yes_dollars_fp": yes_lvls, "no_dollars_fp": no_lvls, "ts_ms": now_ms - 1000},
            seq=1,
            received_at_utc=utc_iso(now_dt - timedelta(seconds=1)),
        )
        hist_list = []
        for idx in range(400):
            ts_h = utc_iso(now_dt - timedelta(seconds=401 - idx))
            hist_list.append((ts_h, seed_bk.immutable_copy()))
        coord._book_history[ticker] = hist_list

        adapter = KalshiWebSocketAdapter(
            config=cfg,
            store=store,
            raw_writer=raw,
            session_id="ws-burst-sess",
            coordinator=coord,
            get_active_market_meta=lambda: mkt_meta,
        )

        # Count SQLite trade insert transactions
        trade_commit_calls = 0
        orig_insert_trades = store.insert_public_trades

        def _counted_insert_trades(trades, source_mode: str = "rest_trades") -> int:
            nonlocal trade_commit_calls
            trade_commit_calls += 1
            return orig_insert_trades(trades, source_mode=source_mode)

        monkeypatch.setattr(store, "insert_public_trades", _counted_insert_trades)
        monkeypatch.setattr(ws_mod, "websockets", object())
        monkeypatch.setattr(ws_mod, "sign_ws_handshake", lambda **_kw: {"KALSHI-ACCESS-KEY": "ro"})

        frames: list[str] = [
            json.dumps({"type": "subscribed", "sid": 11, "msg": {"channel": "orderbook_delta"}}),
            json.dumps({"type": "subscribed", "sid": 12, "msg": {"channel": "trade"}}),
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 11,
                    "seq": 1,
                    "sending_ts_ms": int(time.time() * 1000),
                    "msg": {"market_ticker": ticker, "yes_dollars_fp": yes_lvls, "no_dollars_fp": no_lvls},
                }
            ),
        ]
        for i in range(180):
            seq = i + 2
            frames.append(
                json.dumps(
                    {
                        "type": "orderbook_delta",
                        "sid": 11,
                        "seq": seq,
                        "sending_ts_ms": int(time.time() * 1000),
                        "msg": {
                            "market_ticker": ticker,
                            "side": "yes",
                            "price_dollars": yes_lvls[i % 20][0],
                            "delta_fp": "1.00",
                        },
                    }
                )
            )
            if i < 115:
                frames.append(
                    json.dumps(
                        {
                            "type": "trade",
                            "sid": 12,
                            "seq": i + 1,
                            "msg": {
                                "trade_id": f"ws-burst-tr-{i:04d}",
                                "market_ticker": ticker,
                                "ts_ms": int(time.time() * 1000),
                                "count_fp": "5.00",
                                "yes_price_dollars": "0.4800",
                                "no_price_dollars": "0.5200",
                                "taker_side": "yes",
                            },
                        }
                    )
                )

        poller_ticks_during_burst = 0

        async def _exercise_burst() -> None:
            nonlocal poller_ticks_during_burst
            stop_event = asyncio.Event()
            total_expected_msgs = len(frames) + 2

            class _FakeBurstWs:
                def __init__(self) -> None:
                    self._idx = 0
                    self.role: str | None = None
                    self.sent: list[str] = []

                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb) -> None:
                    return None

                async def send(self, payload: str) -> None:
                    self.sent.append(payload)
                    cmd = json.loads(payload)
                    chans = (cmd.get("params") or {}).get("channels") or []
                    if "cfbenchmarks_value" in chans and "orderbook_delta" not in chans:
                        self.role = "brti"
                    elif "orderbook_delta" in chans:
                        self.role = "l2"

                async def recv(self) -> str:
                    while self.role is None and not stop_event.is_set():
                        await asyncio.sleep(0.002)
                    if self.role == "brti":
                        self._idx += 1
                        if self._idx == 1:
                            return json.dumps({"type": "subscribed", "sid": 13, "msg": {"channel": "cfbenchmarks_value"}})
                        if self._idx == 2:
                            live_ms = int(time.time() * 1000)
                            return json.dumps(
                                {
                                    "type": "cfbenchmarks_value",
                                    "sid": 13,
                                    "seq": 1,
                                    "msg": {
                                        "index_id": "BRTI",
                                        "data": json.dumps({"time": live_ms, "value": "46755.25", "avg_60s": "46752.10", "avg_60s_window_size": 60}),
                                    },
                                }
                            )
                        await stop_event.wait()
                        return json.dumps({"type": "ok"})
                    if self._idx < len(frames):
                        msg = frames[self._idx]
                        self._idx += 1
                        return msg
                    await stop_event.wait()
                    return json.dumps({"type": "ok"})

            monkeypatch.setattr(ws_mod, "_NoRedirectConnect", lambda *_a, **_kw: _FakeBurstWs())

            async def _sibling_poller() -> None:
                nonlocal poller_ticks_during_burst
                while adapter._messages_received < total_expected_msgs:
                    await asyncio.sleep(0)
                    if adapter._messages_received < total_expected_msgs:
                        poller_ticks_during_burst += 1
                stop_event.set()

            await asyncio.gather(adapter.run(stop_event, lambda: ticker), _sibling_poller())

        t0 = time.perf_counter()
        asyncio.run(_exercise_burst())
        elapsed_s = time.perf_counter() - t0

        assert trade_commit_calls <= 12, (
            f"Expected batched SQLite trade commits (<=12 transactions for 115 WS trades), got {trade_commit_calls}"
        )
        assert poller_ticks_during_burst >= 2, (
            f"WS burst starved sibling asyncio tasks (poller_ticks_during_burst={poller_ticks_during_burst})"
        )
        assert elapsed_s < 0.85, f"300-frame WS burst took {elapsed_s:.2f}s (expected <0.85s real-time throughput)"
        assert store.get_db_stats()["public_trades_total"] == 115
        assert adapter.latest_brti is not None and adapter.latest_brti["value"] == "46755.25"
        bad_brti_events = [
            e for e in store.get_recent_health_events(limit=20) if e["event_type"] == "brti_invalid_source_ts"
        ]
        assert bad_brti_events == []
    finally:
        raw.close()
        store.close()


def test_ws_dedicated_brti_socket_isolated_from_l2_storm_and_stale_l2_fast_forwards(tmp_path: Path, monkeypatch) -> None:
    """BRTI runs on its own dedicated WS socket unaffected by L2 storms, and >3.5s stale L2 backlog fast-forwards to a fresh snapshot."""
    import time
    import kalshi_btc_lab.collectors.ws_adapter as ws_mod
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator

    now_dt = utc_now()
    ticker = "KXBTC15M-26DEC111400-00"
    mkt_meta = {
        "ticker": ticker,
        "open_time": utc_iso(now_dt - timedelta(minutes=5)),
        "close_time": utc_iso(now_dt + timedelta(minutes=10)),
        "floor_strike": 46800.0,
        "strike_type": "greater_or_equal",
    }

    key_file = tmp_path / "dummy_ro2.pem"
    key_file.write_text("dummy-test-key", encoding="utf-8")
    cfg = LabConfig(
        data_dir=tmp_path / "data_ws_iso",
        research_dir=None,
        auth_enabled=False,
        kalshi_api_key_id="ro-key-id",
        kalshi_private_key_path=key_file,
        ws_enable_brti=True,
    )
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-iso-sess")
    try:
        store.upsert_markets([{**mkt_meta, "status": "active", "source_kind": "live_collector", "anomaly_flags_json": "[]"}])
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")
        assert coord.status_dict()["paper_account"]["initial_cash_usd"] == "2000.0000"

        adapter = KalshiWebSocketAdapter(
            config=cfg,
            store=store,
            raw_writer=raw,
            session_id="ws-iso-sess",
            coordinator=coord,
            get_active_market_meta=lambda: mkt_meta,
        )
        monkeypatch.setattr(ws_mod, "websockets", object())
        monkeypatch.setattr(ws_mod, "sign_ws_handshake", lambda **_kw: {"KALSHI-ACCESS-KEY": "ro"})
        adapter.STALE_L2_FAST_FORWARD_SECONDS = 3.5
        adapter.FAST_FORWARD_RECONNECT_BACKOFF_SECONDS = 0.01

        opened_sockets: list[dict] = []
        l2_generation = 0
        recovered_book_holder: dict = {}

        async def _exercise() -> None:
            nonlocal l2_generation
            stop_event = asyncio.Event()
            l2_fresh_recovered = asyncio.Event()
            brti_received = asyncio.Event()

            class _FakeSocket:
                def __init__(self) -> None:
                    self.role: str | None = None
                    self.gen: int = 0
                    self.idx: int = 0
                    self.closed: bool = False
                    self.record: dict = {"channels": [], "closed": False}
                    opened_sockets.append(self.record)

                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb) -> None:
                    self.closed = True
                    self.record["closed"] = True

                async def send(self, payload: str) -> None:
                    nonlocal l2_generation
                    cmd = json.loads(payload)
                    chans = (cmd.get("params") or {}).get("channels") or []
                    if chans:
                        self.record["channels"].extend(chans)
                        if "cfbenchmarks_value" in chans and "orderbook_delta" not in chans:
                            self.role = "brti"
                        elif "orderbook_delta" in chans:
                            self.role = "l2"
                            l2_generation += 1
                            self.gen = l2_generation

                async def recv(self) -> str:
                    while self.role is None and not stop_event.is_set():
                        await asyncio.sleep(0.005)
                    if self.role == "brti":
                        self.idx += 1
                        if self.idx == 1:
                            return json.dumps({"type": "subscribed", "sid": 91, "msg": {"channel": "cfbenchmarks_value"}})
                        if self.idx <= 3:
                            live_ms = int(time.time() * 1000)
                            if self.idx == 3:
                                brti_received.set()
                            return json.dumps(
                                {
                                    "type": "cfbenchmarks_value",
                                    "sid": 91,
                                    "seq": self.idx - 1,
                                    "msg": {
                                        "index_id": "BRTI",
                                        "data": json.dumps({"time": live_ms, "value": "46812.50", "avg_60s": "46810.00", "avg_60s_window_size": 60}),
                                    },
                                }
                            )
                        await stop_event.wait()
                        return json.dumps({"type": "ok"})

                    # L2 socket: generation 1 simulates a 15s-stale 400-frame backlog; generation 2 delivers a fresh real-time snapshot!
                    self.idx += 1
                    if self.idx == 1:
                        return json.dumps({"type": "subscribed", "sid": 21, "msg": {"channel": "orderbook_delta"}})
                    if self.idx == 2:
                        return json.dumps({"type": "subscribed", "sid": 22, "msg": {"channel": "trade"}})
                    if self.gen == 1:
                        stale_ms = int(time.time() * 1000) - 15_000
                        if self.idx == 3:
                            return json.dumps(
                                {
                                    "type": "orderbook_snapshot",
                                    "sid": 21,
                                    "seq": 1,
                                    "sending_ts_ms": stale_ms,
                                    "msg": {"market_ticker": ticker, "yes_dollars_fp": [["0.5100", "100.00"]], "no_dollars_fp": [["0.4800", "100.00"]]},
                                }
                            )
                        if self.idx <= 400:
                            return json.dumps(
                                {
                                    "type": "orderbook_delta",
                                    "sid": 21,
                                    "seq": self.idx - 2,
                                    "sending_ts_ms": stale_ms,
                                    "msg": {"market_ticker": ticker, "side": "yes", "price_dollars": "0.5100", "delta_fp": "1.00"},
                                }
                            )
                    else:
                        fresh_ms = int(time.time() * 1000)
                        if self.idx == 3:
                            return json.dumps(
                                {
                                    "type": "orderbook_snapshot",
                                    "sid": 21,
                                    "seq": 1,
                                    "sending_ts_ms": fresh_ms,
                                    "msg": {"market_ticker": ticker, "yes_dollars_fp": [["0.5300", "120.00"]], "no_dollars_fp": [["0.4600", "120.00"]]},
                                }
                            )
                        if self.idx == 4:
                            l2_fresh_recovered.set()
                    await stop_event.wait()
                    return json.dumps({"type": "ok"})

            monkeypatch.setattr(ws_mod, "_NoRedirectConnect", lambda *_a, **_kw: _FakeSocket())

            async def _wait_goal() -> None:
                await asyncio.wait_for(l2_fresh_recovered.wait(), timeout=2.0)
                await asyncio.wait_for(brti_received.wait(), timeout=2.0)
                for _ in range(20):
                    cand = adapter.books.get(ticker)
                    if cand is not None and cand.is_usable:
                        recovered_book_holder["book"] = cand.immutable_copy()
                        break
                    await asyncio.sleep(0.01)
                stop_event.set()

            await asyncio.gather(adapter.run(stop_event, lambda: ticker), _wait_goal())

        asyncio.run(_exercise())

        brti_socks = [s for s in opened_sockets if s["channels"] == ["cfbenchmarks_value"]]
        l2_socks = [s for s in opened_sockets if "orderbook_delta" in s["channels"]]
        assert len(brti_socks) == 1, f"BRTI must run on 1 dedicated unbroken socket, got {opened_sockets}"
        assert len(l2_socks) >= 2, f"Stale L2 socket must fast-forward reconnect without dropping BRTI socket, got {opened_sockets}"
        bk = recovered_book_holder.get("book")
        assert bk is not None and bk.is_usable
        assert (int(time.time() * 1000) - int(bk.exchange_ts_ms or 0)) < 2500
        assert adapter.latest_brti is not None and adapter.latest_brti["value"] == "46812.50"

        # Verify raw JSONL files written via fast envelope splicer remain 100% valid JSON envelopes
        for raw_jsonl in cfg.raw_dir.rglob("*.jsonl"):
            for ln in raw_jsonl.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                parsed_env = json.loads(ln)
                assert parsed_env["schema_version"] == 1
                assert "ws_message" in parsed_env
    finally:
        raw.close()
        store.close()
