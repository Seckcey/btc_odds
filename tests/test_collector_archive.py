"""The collector's faster archive cleanup must match the real base store exactly. Synthetic trades only."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import itertools
import json
from pathlib import Path
import re
import shutil
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from kalshi_btc_lab import cli, storage
from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors import archive_store
from kalshi_btc_lab.collectors.archive_store import CollectorStore
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso

OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=15)
TICKER, OTHER, OLD = "KXBTC15M-26DEC190515-15", "KXBTC15M-26DEC190530-30", "KX-OLD"
KEY = f"trades_by_market/{TICKER}.parquet"
COUNT = 1000  # More than two of the base store's batches of 450.
VERIFIED = [f"a{i:04d}" for i in range(COUNT)]
EMPTY = hashlib.sha256(b"").hexdigest()


def trade(trade_id, ticker=TICKER, second=0):
    at = utc_iso(OPEN + timedelta(seconds=second / 10))
    return dict(trade_id=trade_id, ticker=ticker, created_time=at, received_at_utc=at, count_fp="1",
                yes_price_dollars="0.5000", no_price_dollars="0.5000", taker_side="yes")


@pytest.fixture
def open_store(tmp_path, monkeypatch):
    """Open seeded stores that differ only in their class. The clock is fixed, so whole files can be compared."""
    for module in (storage, archive_store):
        monkeypatch.setattr(module, "utc_iso", lambda at=None: utc_iso(at or CLOSE))
    stores = []

    def build(kind):
        store = kind(tmp_path / str(len(stores)) / "state" / "lab.sqlite3")
        stores.append(store)
        store.upsert_markets([dict(ticker=TICKER, open_time=utc_iso(OPEN), close_time=utc_iso(CLOSE), status="active")])
        store.insert_public_trades([trade(t, second=i) for i, t in enumerate(VERIFIED)])
        # Two trades arrived after the archive was checked. Three belong to another market.
        store.insert_public_trades([trade("late-1"), trade("late-2")])
        store.insert_public_trades([trade(f"b{i}", OTHER) for i in range(3)])
        store.record_parquet_manifest(dataset_key=KEY, row_count=1, sha256="earlier")
        with store._lock:
            store._conn.execute("UPDATE seen_trade_receipts SET is_override = 1 WHERE trade_id IN ('a0003', 'late-1', 'b1')")
            store._conn.commit()
        store._cold_trade_receipt_cache.update({TICKER: {"a0001": "x"}, OTHER: {"b1": "y"}})
        return store

    yield build
    for store in stores:
        store.close()


def dump(store):
    """Read every table through a separate connection, so only committed data counts."""
    with closing(sqlite3.connect(store.db_path)) as db:
        # Health events also save a processor clock, which differs every time.
        return [re.sub(r'"_recorded_monotonic_ns": \d+', "", line) for line in db.iterdump()]


def left(store):
    return [t["trade_id"] for t in store.iter_market_public_trades(TICKER)]


def parquet_dir(store):
    return store.db_path.parent.parent / "parquet"


def archive_file(store):
    return parquet_dir(store) / KEY


def forget_archive(store):
    """The seeded store lists an archive that has no file."""
    with store._lock:
        store._conn.execute("DELETE FROM parquet_export_manifest")
        store._conn.commit()


def lose_the_file(store):
    archive_file(store).unlink()


def late_trade(store):
    assert store.insert_public_trades([trade("late-3")]) == 1


def corrected_trade(store):
    """Another feed had it earlier. Its archive has the same number of trades then, but not the same content."""
    earlier = trade("a0005", second=5) | dict(received_at_utc=utc_iso(OPEN - timedelta(seconds=1)))
    assert store.insert_public_trades([earlier]) == 0


def export(store, minutes=10, exporter=None):
    """One real export, this many minutes after the market closed. An exporter checks the receipts the first time only."""
    pytest.importorskip("pyarrow.parquet")
    exporter = exporter or ParquetAnalytics(parquet_dir(store))
    status = exporter.export_all(store, now_override=CLOSE + timedelta(minutes=minutes))
    assert status["export_errors"] == []


def archive(store, minutes=10):
    """The first export after the end saves a game. The next one removes its trades from the database."""
    export(store, minutes)
    export(store, minutes + 5)


def put_in_place(store, ids=VERIFIED, ticker=TICKER):
    """As if the last export had saved an archive with these trades."""
    key = f"trades_by_market/{ticker}.parquet"
    store.attach_parquet_dir(parquet_dir(store))
    (parquet_dir(store) / key).parent.mkdir(parents=True, exist_ok=True)
    (parquet_dir(store) / key).touch()
    store.record_parquet_manifest(dataset_key=key, row_count=len(ids), sha256=EMPTY)


def save(store, ids=VERIFIED, prune=True, ticker=TICKER, sha256=EMPTY):
    return store.finalize_market_trades_archive(
        ticker=ticker, dataset_key=f"trades_by_market/{ticker}.parquet", row_count=len(ids), sha256=sha256,
        verified_trade_ids=ids, prune=prune)


def finalize(store, ids=VERIFIED, prune=True, ticker=TICKER):
    put_in_place(store, ids, ticker)
    return save(store, ids, prune, ticker)


@pytest.mark.parametrize("prune", [True, False])
@pytest.mark.parametrize("ids,removed", [
    (VERIFIED, COUNT),
    (VERIFIED + VERIFIED[::7] + ["never-stored", "never-stored"], COUNT),
    (["b0", "b1", "a0000", "x' OR 1=1 --"], 1),  # Another market's trades stay, even when listed.
    ([], 0),
])
def test_same_result_as_the_base_store(open_store, ids, removed, prune):
    base, fast = open_store(OperationalStore), open_store(CollectorStore)
    assert dump(base) == dump(fast)
    for store in (base, fast):
        put_in_place(store, ids)
        assert save(store, ids, prune, sha256=EMPTY if prune else "new") == (removed if prune else 0)
    # Rows, flags, receipts, counters and the manifest.
    assert dump(base) == dump(fast)
    assert base._cold_trade_receipt_cache == fast._cold_trade_receipt_cache == {OTHER: {"b1": "y"}}
    assert {"late-1", "late-2"} <= set(left(fast)) and len(left(fast)) == COUNT + 2 - (removed if prune else 0)
    assert len(fast.iter_market_public_trades(OTHER)) == 3
    assert fast.get_pruned_trade_tickers() == ({TICKER} if prune else set())
    manifest = fast.get_parquet_manifest(KEY)
    assert manifest["sha256"] == (EMPTY if prune else "new") and (manifest["pruned_at_utc"] is not None) == prune


@pytest.mark.parametrize("step", [
    "BEFORE DELETE ON main.public_trades WHEN OLD.trade_id = 'a0700'",
    "BEFORE UPDATE ON main.observed_markets",
    "BEFORE INSERT ON main.parquet_export_manifest",
    "BEFORE UPDATE ON main.seen_trade_receipts",
])
def test_a_failure_at_any_step_changes_nothing(open_store, step):
    base, fast = open_store(OperationalStore), open_store(CollectorStore)
    put_in_place(fast)
    before = dump(fast)
    fast._conn.execute(f"CREATE TEMP TRIGGER fail {step} BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        save(fast)
    assert dump(fast) == before and not fast._conn.in_transaction and log_limit(fast) == 1000
    assert fast.get_parquet_manifest(KEY)["pruned_at_utc"] is None and TICKER in fast._cold_trade_receipt_cache
    # The next attempt completes as if nothing had happened.
    fast._conn.execute("DROP TRIGGER fail")
    assert save(fast) == finalize(base) == COUNT
    assert dump(fast) == dump(base)


def log_limit(store):
    """SQLite copies its log into the database file when it has this many pages."""
    return store._conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]


def set_statistics(store, rows, alike):
    """As if somebody had analyzed the database when its tables had this many rows."""
    store._conn.execute("ANALYZE")
    store._conn.execute("UPDATE sqlite_stat1 SET stat = ? || CASE WHEN idx LIKE 'sqlite_autoindex%' THEN ' 1' ELSE ? END",
                        (rows, f" {alike} 1"))
    store._conn.commit()
    store._conn.execute("ANALYZE sqlite_schema")  # Use them.


@pytest.mark.parametrize("rows", [1, 10, 30, 1000, 100_000, 3_000_000])
def test_no_statistics_make_a_cleanup_read_whole_tables(open_store, rows):
    """SQLite chooses its way by statistics, and they can be old. A wrong choice reads millions of rows under a lock."""
    store = open_store(CollectorStore)
    ids = VERIFIED[:archive_store.LIST_ROWS]
    for alike in (1, rows):
        set_statistics(store, rows, alike)
        for sql, values, index in (
            (archive_store.PRUNE_TRADES.format(",".join("?" * len(ids))), (*ids, TICKER), "(trade_id=?)"),
            (archive_store.LOST_RECEIPTS, dict(ticker=TICKER), "(ticker=?)"),
            (archive_store.STEP_END, (TICKER, 0, 5), "(ticker=? AND rowid>?)"),
            (archive_store.REMOVE_RECEIPTS, (TICKER, 0, 5), "(ticker=? AND rowid>? AND rowid<?)"),
            (archive_store.ARCHIVED_MARKETS_WITH_RECEIPTS, (), "SEARCH s USING INDEX idx_seen_trades_tkr"),
        ):
            plan = [row["detail"] for row in store._conn.execute("EXPLAIN QUERY PLAN " + sql, values)]
            assert index in " ".join(plan), (alike, plan)
            assert not [step for step in plan if step.startswith(("SCAN", "USE TEMP")) and step not in ("SCAN o", "SCAN m")], (alike, plan)


def test_an_archive_removes_its_trades_in_a_few_statements(open_store):
    """One statement per trade held the shared lock for longer."""
    store, ran = open_store(CollectorStore), []
    store._conn.set_trace_callback(ran.append)
    assert finalize(store) == COUNT
    store._conn.set_trace_callback(None)
    assert len([sql for sql in ran if sql.startswith("DELETE FROM public_trades")]) == 3


def test_a_long_history_does_not_slow_down_an_archive(open_store):
    store = open_store(CollectorStore)
    with store._lock:
        store._conn.executemany(
            "INSERT INTO observed_markets (ticker, first_seen_utc, trades_exported_and_pruned) VALUES (?, ?, 1)",
            ((f"OLD-{i:05d}", utc_iso(OPEN)) for i in range(30_000)))
        store._conn.commit()
    thousands = []  # SQLite calls this once for every 1,000 steps of its work.
    for connection in (store._conn, store._read_conn):
        connection.set_progress_handler(lambda: thousands.append(1), 1000)
    assert finalize(store) == COUNT
    assert len(thousands) < 100


def test_no_error_gets_out_after_an_archive_is_saved(open_store):
    """The export would report an archive that is saved as failed."""
    store, saved = open_store(CollectorStore), []
    put_in_place(store)

    class Connection:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            return getattr(self.real, name)

        def commit(self):
            self.real.commit()
            saved.append(0)

        def execute(self, *command):
            if saved:
                saved.append(command)
                raise MemoryError("synthetic")
            return self.real.execute(*command)

    real = store._conn, store._read_conn
    store._conn, store._read_conn = map(Connection, real)
    assert save(store) == COUNT and len(saved) == 3
    store._conn, store._read_conn = real
    assert left(store) == ["late-1", "late-2"] and store.get_pruned_trade_tickers() == {TICKER}
    # The last step of every export sets the limit back if that failed here.
    assert log_limit(store) != 1000 and drop_archived_receipts(store) == 0 and log_limit(store) == 1000


@pytest.mark.parametrize("reading", [False, True])
def test_live_prices_do_not_wait_while_sqlite_copies_its_log(open_store, monkeypatch, reading):
    """SQLite writes a save to its log. When the log is long, it copies all of it into the database file at once."""
    store, same = open_store(CollectorStore), []
    put_in_place(store)
    monkeypatch.setattr(archive_store, "LOG_PAGES", 1)  # As if every save made the log long.
    store._conn.execute("PRAGMA wal_autocheckpoint = 1")
    before, real = store.db_path.read_bytes(), store._lock

    class Lock:
        def __enter__(self):
            real.acquire()
            self.file = store.db_path.read_bytes()

        def __exit__(self, *error):
            same.append(store.db_path.read_bytes() == self.file)
            real.release()

    unfinished = store._read_conn.execute("SELECT trade_id FROM public_trades") if reading else None
    store._lock = Lock()
    assert save(store) == COUNT
    store._lock = real
    # An unfinished read stops the copy. That is no error, because SQLite does it after a later save.
    assert len(same) > 1 and all(same) and (store.db_path.read_bytes() == before) == reading
    assert log_limit(store) == 1
    del unfinished


def test_real_export_keeps_every_trade_and_refuses_repeats(open_store):
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    forget_archive(store)
    hot = store.iter_market_public_trades(TICKER)
    export(store)
    first = archive_file(store).read_bytes()
    export(store, minutes=15)
    assert left(store) == [] and store.get_pruned_trade_tickers() == {TICKER}
    archive, manifest = archive_file(store), store.get_parquet_manifest(KEY)
    assert parquet.read_table(archive).to_pylist() == hot and len(hot) == manifest["row_count"] == COUNT + 2
    assert manifest["sha256"] == hashlib.sha256(first).hexdigest() and archive.read_bytes() == first
    assert store.insert_public_trades([trade("a0001"), trade("late-1")]) == 0 and left(store) == []


def test_a_running_game_is_not_saved_until_it_ends(open_store):
    """Saving it again every five minutes is work that competes with live prices. Its trades stay in the database."""
    store = open_store(CollectorStore)
    forget_archive(store)
    for minutes in (-10, 0, 1):
        export(store, minutes)
        assert not archive_file(store).exists() and store.get_parquet_manifest(KEY) is None
        # This market has no closing time on record, so it is saved every time, as before.
        assert (parquet_dir(store) / f"trades_by_market/{OTHER}.parquet").exists()
    export(store, minutes=2)
    assert archive_file(store).exists() and len(left(store)) == COUNT + 2
    export(store, minutes=7)
    assert left(store) == []


def damage_the_file(store):
    archive_file(store).write_bytes(b"damaged")


def make_the_file_unreadable(store):
    archive_file(store).unlink()
    archive_file(store).mkdir()


def older_archive_of_the_running_game(store):
    forget_archive(store)
    with closing(OperationalStore(store.db_path)) as older:
        export(older, minutes=-10)
    late_trade(store)


@pytest.mark.parametrize("change", [forget_archive, lose_the_file, damage_the_file, make_the_file_unreadable])
def test_the_trades_of_a_game_stay_until_their_archive_is_in_place(open_store, change):
    """Then nothing that goes wrong with the next archive can lose them. The base store saves a running game every five
    minutes, so at the end it has a file with nearly all trades there."""
    store = open_store(CollectorStore)
    forget_archive(store)
    export(store)
    same = store.get_parquet_manifest(KEY)["sha256"]
    change(store)
    trades = left(store)
    assert save(store, trades, sha256=same) == 0 and left(store) == trades and store.get_pruned_trade_tickers() == set()
    record = store.get_parquet_manifest(KEY)
    assert record["sha256"] == same and record["row_count"] == len(trades) and record["pruned_at_utc"] is None


@pytest.mark.parametrize("change", [late_trade, corrected_trade, older_archive_of_the_running_game])
def test_the_trades_of_a_game_stay_while_its_archive_still_changes(open_store, change):
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    forget_archive(store)
    export(store)
    change(store)
    trades = store.iter_market_public_trades(TICKER)
    export(store, minutes=15)
    assert store.iter_market_public_trades(TICKER) == trades and store.get_pruned_trade_tickers() == set()
    assert parquet.read_table(archive_file(store)).to_pylist() == trades
    export(store, minutes=20)
    assert left(store) == [] and parquet.read_table(archive_file(store)).to_pylist() == trades


def test_a_trade_corrected_between_the_two_exports_never_counts_again(open_store, monkeypatch):
    """The recorder was off for 12 hours in between, and the corrected archive does not get its final name at first."""
    store = open_store(CollectorStore)
    forget_archive(store)
    finish_backfill(store)
    total = store.get_db_stats()["public_trades_total"]
    export(store)
    corrected_trade(store)
    with monkeypatch.context() as patch:
        fail_to_name_the_archive(patch, 1)
        failed_export(store, minutes=13 * 60)
        assert store.insert_public_trades([trade("a0005", second=5)]) == 0
    archive(store, minutes=13 * 60 + 5)
    assert left(store) == [] and store.insert_public_trades([trade("a0005", second=5)]) == 0
    assert store.get_db_stats()["public_trades_total"] == total


@pytest.mark.parametrize("minutes", [10, 13 * 60])
def test_a_game_whose_archive_gets_no_final_name_stays_in_the_database(open_store, monkeypatch, minutes):
    """Its receipts stay too, however old they are, so a repeat never counts."""
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    forget_archive(store)
    finish_backfill(store)
    total = store.get_db_stats()["public_trades_total"]
    with monkeypatch.context() as patch:
        attempts = fail_to_name_the_archive(patch, 99)
        for later in (0, 5, 10):
            failed_export(store, minutes + later)
        assert len(attempts) > 3 and not archive_file(store).exists() and len(left(store)) == COUNT + 2
        assert len(store.get_first_trade_receipts_for_ticker(TICKER)) == COUNT + 2
        assert store.insert_public_trades([trade("a0001"), trade("late-1")]) == 0
        forget_archive(store)
    archive(store, minutes + 15)
    assert left(store) == [] and parquet.read_metadata(archive_file(store)).num_rows == COUNT + 2
    assert store.insert_public_trades([trade("a0002")]) == 0 and store.get_db_stats()["public_trades_total"] == total


def test_the_archive_in_place_is_complete_whatever_happens_to_the_next_one(open_store, monkeypatch):
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    forget_archive(store)
    finish_backfill(store)
    total = store.get_db_stats()["public_trades_total"]
    export(store)
    fail_to_name_the_archive(monkeypatch, 99)
    failed_export(store, minutes=15)
    assert left(store) == [] and parquet.read_metadata(archive_file(store)).num_rows == COUNT + 2
    forget_archive(store)
    with closing(CollectorStore(store.db_path)) as again:
        export(again, minutes=13 * 60)
        assert again.get_parquet_manifest(KEY)["row_count"] == COUNT + 2
        assert again.insert_public_trades([trade("a0002")]) == 0 and again.get_db_stats()["public_trades_total"] == total


def test_late_trades_of_an_archived_game_go_as_in_the_base_store(open_store):
    """They leave at once. A receipt that another program deleted does not come back, because the archive in the final
    place does not have that trade yet."""
    dumps = []
    for kind in (OperationalStore, CollectorStore):
        store = started_with_history(open_store, kind)
        exporter = ParquetAnalytics(parquet_dir(store))
        export(store, 20, exporter)
        store.insert_public_trades([trade("late-3"), trade("late-4")])
        lose_a_receipt(store, "late-4")
        export(store, 25, exporter)
        assert left(store) == [] and store.get_parquet_manifest(KEY)["row_count"] == COUNT + 4
        dumps.append(dump(store))
    assert dumps[0] == dumps[1]


def test_a_lost_receipt_is_back_when_its_market_is_archived(open_store):
    """Another program deletes the receipt of a trade while the game runs. After the game, that trade comes in again
    while its archive is away. The base store has the receipt back by then, from its archive of the running game."""
    for kind in (OperationalStore, CollectorStore):
        store = open_store(kind)
        forget_archive(store)
        finish_backfill(store)
        export(store, minutes=-10)
        store.record_parquet_manifest(dataset_key="trades_by_market/GONE.parquet", row_count=1, sha256="x")
        lose_a_receipt(store)
        with closing(kind(store.db_path)) as again:
            archive(again)
            away = archive_file(store).rename(parquet_dir(store) / "away")
            assert again.insert_public_trades([trade("a0005", second=5)]) == 0 and left(again) == []
            away.rename(archive_file(store))
            assert again.get_db_stats()["public_trades_total"] == COUNT + 6


def test_a_receipt_that_came_back_does_not_hide_another_lost_one(open_store):
    """Another program deletes a receipt of an archived market and one of a running market, which is archived next."""
    store = started_with_history(open_store, CollectorStore)
    store.insert_public_trades([trade("n1", "KX-NEXT"), trade("n2", "KX-NEXT")])
    lose_a_receipt(store, "a0005")
    lose_a_receipt(store, "n1")
    finalize(store, ["n1", "n2"], ticker="KX-NEXT")
    with closing(CollectorStore(store.db_path)) as again:
        start(again)
        found = again._conn.execute("SELECT trade_id FROM seen_trade_receipts WHERE trade_id IN ('a0005', 'n1')").fetchall()
        assert len(found) == 2


def test_the_saved_total_includes_a_receipt_that_came_back(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    lose_a_receipt(store)
    new_trade(store, "n1")
    assert finalize(store) == COUNT and receipt_counts(store) == (COUNT + 7, COUNT + 7)


def test_only_trades_that_leave_get_their_receipt_back(open_store):
    """A trade can come in after the export read the game. No archive has it yet. If the next one goes wrong, a repeat
    may be all that is left of it, and a receipt would refuse that repeat."""
    store = open_store(CollectorStore)
    lose_a_receipt(store, "a0005")
    lose_a_receipt(store, "late-1")
    assert finalize(store) == COUNT and left(store) == ["late-1", "late-2"]
    receipts = store.get_first_trade_receipts_for_ticker(TICKER)
    assert "a0005" in receipts and "late-2" in receipts and "late-1" not in receipts


def test_the_check_for_open_paper_trades_waits_for_nobody(open_store):
    """The price loop asks this every minute. An export reads a whole game at a time under one lock, and saves need the other."""
    store, answers = open_store(CollectorStore), []
    episodes = [("e1", "open", {"why": "synthetic"}), ("e2", "closed", {}), ("e3", "open", {})]
    for second, (name, state, details) in enumerate(episodes):
        store.upsert_paper_episode(dict(
            episode_id=name, experiment_id="exp", ticker=TICKER, side="yes", state=state, details=details,
            opened_at_utc=utc_iso(OPEN - timedelta(seconds=second)), committed_cash_usd="0.52",
            realized_net_proceeds_usd="0", open_quantity="1", total_fees_usd="0.02"))
    asking = threading.Thread(target=lambda: answers.append(store.get_all_open_paper_episodes()), daemon=True)
    with store._read_lock, store._lock:
        asking.start()
        asking.join(5)
        assert not asking.is_alive()
    assert answers == [OperationalStore.get_all_open_paper_episodes(store)]
    assert [(e["episode_id"], e["details"]) for e in answers[0]] == [("e3", {}), ("e1", {"why": "synthetic"})]
    store.close()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        store.get_all_open_paper_episodes()


def import_package(config):
    cli.cmd_import_package(config, force=True)


@pytest.mark.parametrize("command", [cli.cmd_serve, cli.cmd_collect_once, import_package])
def test_commands_that_archive_games_use_it(tmp_path, monkeypatch, command):
    assert cli.CollectorStore is CollectorStore
    built = []

    class Recorded(CollectorStore):
        def __init__(self, path):
            super().__init__(path)
            built.append(self)

    class Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(cli, "CollectorStore", Recorded)
    for next_step in ("RawEventWriter", "import_research_package"):
        monkeypatch.setattr(cli, next_step, stop)
    config = LabConfig(data_dir=tmp_path / "data", research_dir=tmp_path, auth_enabled=False)
    with pytest.raises(Stop):
        command(config)
    [store] = built
    assert store.db_path == config.db_path
    store.close()


@pytest.mark.skipif(not Path("/proc/thread-self/io").exists(), reason="Counts this thread's reads through Linux")
def test_live_trades_do_not_reread_every_receipt_from_the_file(tmp_path):
    """This list is larger than SQLite's own 2 MB cache, so counting it for each new trade would read it all again."""
    def reads():
        return int(re.search(r"syscr: (\d+)", Path("/proc/thread-self/io").read_text())[1])

    with closing(CollectorStore(tmp_path / "state" / "lab.sqlite3")) as store:
        with store._lock:
            store._conn.executemany(
                "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc) VALUES (?, ?, ?)",
                ((f"old-{i:07d}", OTHER, utc_iso(OPEN)) for i in range(200_000)))
            store._conn.execute("INSERT INTO system_kv_state VALUES (?, ?, ?)", (
                storage.BACKFILL_STATE_KV_KEY, '{"complete": true, "hot_receipts_count": 200000}', utc_iso(OPEN)))
            store._conn.commit()
        store.insert_public_trades([trade("first")])
        before = reads()
        for i in range(5):
            store.insert_public_trades([trade(f"live-{i}")])
        assert reads() - before < 500  # One full read of this list is well over 1,000 pages.
        saved = store._conn.execute("SELECT value_json FROM system_kv_state WHERE state_key = ?",
                                    (storage.BACKFILL_STATE_KV_KEY,)).fetchone()[0]
        assert json.loads(saved)["hot_receipts_count"] == 200_006


def receipt_counts(store):
    """The saved total and a real count, both read through a separate connection."""
    with closing(sqlite3.connect(store.db_path)) as db:
        saved = db.execute("SELECT value_json FROM system_kv_state WHERE state_key = ?",
                           (storage.BACKFILL_STATE_KV_KEY,)).fetchone()[0]
        return json.loads(saved)["hot_receipts_count"], db.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0]


def finish_backfill(store):
    with store._lock:
        store._conn.execute("INSERT INTO system_kv_state VALUES (?, '{\"complete\":true,\"hot_receipts_count\":0}', ?)",
                            (storage.BACKFILL_STATE_KV_KEY, utc_iso(CLOSE)))
        store._conn.commit()
    store.insert_public_trades([trade("first", OTHER)])


def new_trade(store, name, ticker=OTHER):
    store.insert_public_trades([trade(name, ticker)])


def archive_first_market(store):
    finalize(store, VERIFIED + ["late-1", "late-2"])


def drop_archived_receipts(store):
    """The recorder does this 12 hours after a market closes."""
    return store.prune_cold_trade_receipts(parquet_dir(store), now_override=CLOSE + timedelta(days=1))


def clear_old_receipts(store):
    archive_first_market(store)
    return drop_archived_receipts(store)


def fail_on(store, step, action):
    store._conn.execute(f"CREATE TEMP TRIGGER fail BEFORE {step} BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        action()
    store._conn.rollback()
    store._conn.execute("DROP TRIGGER fail")


def new_trades(store):
    assert store.insert_public_trades([trade("n1", OTHER), trade("n2", OTHER)]) == 2


def repeats(store):
    assert store.insert_public_trades([trade("b0", OTHER), trade("n1", OTHER), trade("n1", OTHER)]) == 1


def earlier_receipt(store):
    store.insert_public_trades([dict(trade("b1", OTHER), received_at_utc=utc_iso(OPEN - timedelta(seconds=9)))])


def cleanup(store):
    assert clear_old_receipts(store) == COUNT + 2


def cleanup_of_the_newest_receipts(store):
    """The next new receipt then uses the same row numbers again."""
    store.insert_public_trades([trade("late-3")])
    finalize(store, ["late-3"])
    assert clear_old_receipts(store) == COUNT + 3


def cleanup_of_every_receipt(store):
    with store._lock:
        for table in ("seen_trade_receipts", "public_trades"):
            store._conn.execute(f"UPDATE {table} SET ticker = ?", (TICKER,))
        store._conn.commit()
    finalize(store, ["b0", "b1", "b2", "first"])
    assert clear_old_receipts(store) == COUNT + 6


def trade_from_the_archive_again(store):
    clear_old_receipts(store)
    store._cold_trade_receipt_cache[TICKER] = {"a0001": utc_iso(CLOSE)}
    assert store.insert_public_trades([trade("a0001")]) == 0
    assert store._conn.execute("SELECT is_override FROM seen_trade_receipts WHERE trade_id = 'a0001'").fetchone()[0] == 1


def broken_batch(store):
    with pytest.raises(KeyError):
        store.insert_public_trades([trade("n1", OTHER), dict(trade_id="n2", ticker=OTHER)])


def broken_batch_undone(store):
    broken_batch(store)
    store._conn.rollback()


def failed_save(store):
    fail_on(store, "UPDATE ON main.system_kv_state", lambda: new_trades(store))


def failed_cleanup(store):
    fail_on(store, "UPDATE ON main.system_kv_state", lambda: clear_old_receipts(store))


def another_program_writes(store):
    with closing(sqlite3.connect(store.db_path)) as db:
        db.execute("DELETE FROM seen_trade_receipts WHERE trade_id IN ('a0005', 'a0006')")
        db.commit()


def same_trade_from_another_program_in_a_failed_save(store):
    """The other program saves the receipt between this store's lookup and its own save, which is then undone."""
    clear_old_receipts(store)

    def lookup(ticker, trade_id):
        with closing(sqlite3.connect(store.db_path)) as db:
            db.execute("INSERT INTO seen_trade_receipts VALUES (?, ?, ?, 0)", (trade_id, ticker, utc_iso(CLOSE)))
            db.commit()
        return True, utc_iso(CLOSE)

    store._lookup_cold_archived_trade_receipt = lookup
    fail_on(store, "UPDATE ON main.system_kv_state", lambda: store.insert_public_trades([trade("a0001")]))
    del store._lookup_cold_archived_trade_receipt


@pytest.mark.parametrize("step", [
    new_trades, repeats, earlier_receipt, cleanup, cleanup_of_the_newest_receipts, cleanup_of_every_receipt,
    trade_from_the_archive_again, broken_batch, broken_batch_undone, failed_save, failed_cleanup, another_program_writes,
    same_trade_from_another_program_in_a_failed_save,
])
def test_saved_receipt_total_is_always_a_real_count(open_store, step):
    base, fast = open_store(OperationalStore), open_store(CollectorStore)
    for store in (base, fast):
        finish_backfill(store)
        step(store)
    # The next new trade corrects a wrong total, so look before it too.
    assert receipt_counts(base) == receipt_counts(fast)
    for i in range(3):
        for store in (base, fast):
            store.insert_public_trades([trade(f"after-{i}", OTHER)])
            saved, real = receipt_counts(store)
            assert saved == real
    assert dump(base) == dump(fast)


def pauses(monkeypatch, action):
    """Remove 100 old receipts at a time, and run an action in every pause."""
    monkeypatch.setattr(archive_store, "STEP_ROWS", 100)
    monkeypatch.setattr(archive_store, "sleep", lambda seconds: action())


def test_live_trades_are_saved_between_the_steps_of_a_cleanup(open_store, monkeypatch):
    """Another thread saves a trade in every pause. It could not if the cleanup kept the lock."""
    store, totals = open_store(CollectorStore), []
    finish_backfill(store)
    archive_first_market(store)

    def live():
        saving = threading.Thread(target=new_trade, args=(store, f"live-{len(totals)}"), daemon=True)
        saving.start()
        saving.join(10)
        assert not saving.is_alive()
        totals.append(receipt_counts(store))

    pauses(monkeypatch, live)
    assert drop_archived_receipts(store) == COUNT + 2
    assert len(totals) == 11 and all(saved == real for saved, real in totals)
    assert receipt_counts(store) == (15, 15) and len(store.iter_market_public_trades(OTHER)) == 15


def test_the_rest_of_the_old_receipts_wait_after_an_error(open_store, monkeypatch):
    """A trade without a receipt is looked up in its archive. The next cleanup takes the rest."""
    store = open_store(CollectorStore)
    finish_backfill(store)
    archive_first_market(store)
    pauses(monkeypatch, lambda: None)
    store._conn.execute("CREATE TEMP TRIGGER fail BEFORE DELETE ON main.seen_trade_receipts WHEN OLD.trade_id = 'a0700' "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        drop_archived_receipts(store)
    assert not store._conn.in_transaction and receipt_counts(store) == (COUNT + 6 - 700, COUNT + 6 - 700)
    store._conn.execute("DROP TRIGGER fail")
    assert drop_archived_receipts(store) == COUNT + 2 - 700 and receipt_counts(store) == (4, 4)


def an_older_file_is_in_place(store):
    """A late trade was archived, but the new file could not get its final name yet."""
    late_trade(store)
    save(store, ["late-3"], sha256="new")


def another_late_trade(store):
    new_trade(store, "late-4", TICKER)


@pytest.mark.parametrize("before", [lambda store: None, an_older_file_is_in_place])
@pytest.mark.parametrize("change", [another_late_trade, forget_archive, lose_the_file])
@pytest.mark.parametrize("moment", ["exists", "open", "pause"])
def test_a_change_during_a_cleanup_ends_as_in_the_base_store(open_store, monkeypatch, moment, change, before):
    """The base store looks whether the file is there and then removes all old receipts of a game at once. A change right after
    that look is the same here, also while this store reads the file. One in a pause ends as if it came after the cleanup."""
    ends = []
    for kind in (OperationalStore, CollectorStore):
        store, changed = open_store(kind), []
        finish_backfill(store)
        archive_first_market(store)
        before(store)

        def once():
            if not changed:
                changed.append(True)
                change(store)

        with monkeypatch.context() as patch:
            pauses(patch, once if moment == "pause" else lambda: None)
            if moment != "pause":
                name = moment if kind is CollectorStore else "exists"

                def look(file, *args, real=getattr(Path, name), **options):
                    found = real(file, *args, **options)
                    if file == archive_file(store):
                        once()
                    return found

                patch.setattr(Path, name, look)
            removed = drop_archived_receipts(store)
        assert changed or (moment, kind) == ("pause", OperationalStore)
        once()
        # The saved total is part of the counts. Only the time of its last save can differ.
        rows = [row for row in dump(store) if storage.BACKFILL_STATE_KV_KEY not in row]
        ends.append((removed, receipt_counts(store), rows))
    assert ends[0] == ends[1]


def two_old_games(store, newest):
    """Both are archived. One also has the newest receipts, and new receipts get the same row numbers once those are gone."""
    finish_backfill(store)
    store.upsert_markets([dict(ticker=OLD, close_time=utc_iso(CLOSE), status="finalized")])
    store.insert_public_trades([trade(f"old-{i}", OLD) for i in range(150)])
    store.insert_public_trades([trade(f"newest-{i}", newest) for i in range(150)])
    for game in (TICKER, OLD):
        finalize(store, [row["trade_id"] for row in store.iter_market_public_trades(game)], ticker=game)


@pytest.mark.parametrize("newest", [TICKER, OLD])
@pytest.mark.parametrize("another", [None, "before", "after"])
def test_one_save_for_two_old_games_keeps_both_receipts_or_none(open_store, monkeypatch, another, newest):
    """The base store removes all old receipts at once, before or after such a save. Here the save comes in every pause in turn.
    If another program saves in the same pause, before or after it, everything goes in one step."""
    for pause in itertools.count():
        store, moments = open_store(CollectorStore), itertools.count()
        two_old_games(store, newest)
        if another == "before":
            new_trade(store, "newest of all")

        def another_program(sql):
            with closing(sqlite3.connect(store.db_path)) as db:
                db.execute(sql)
                db.commit()

        def save_in_this_pause():
            if next(moments) == pause:
                if another == "before":  # The first late trade gets its number.
                    another_program("DELETE FROM seen_trade_receipts WHERE trade_id = 'newest of all'")
                assert store.insert_public_trades([trade("late-a"), trade("late-b", OLD)]) == 2
                if another == "after":
                    another_program("INSERT INTO system_kv_state VALUES ('another program', '{}', '')")

        pauses(monkeypatch, save_in_this_pause)
        monkeypatch.setattr(archive_store, "STEP_ROWS", 275)
        removed = drop_archived_receipts(store)
        if next(moments) <= pause:
            break
        kept = {row[0] for row in store._conn.execute("SELECT trade_id FROM seen_trade_receipts WHERE ticker IN (?, ?)", (TICKER, OLD))}
        assert kept == {"late-a", "late-b"} or another and not kept, pause
        assert removed == COUNT + 304 - len(kept) and receipt_counts(store) == (4 + len(kept), 4 + len(kept))
    assert pause > 5


def test_receipts_go_in_one_step_while_their_archive_waits_for_its_final_name(open_store, monkeypatch):
    """If the record gets lost then, a repeat is all that is left of the late trade. It must count as new, as in the base
    store, so its receipt must not outlast the others."""
    store, ran = open_store(CollectorStore), []
    finish_backfill(store)
    archive_first_market(store)
    an_older_file_is_in_place(store)
    pauses(monkeypatch, lambda: forget_archive(store))
    store._conn.set_trace_callback(ran.append)
    assert drop_archived_receipts(store) == COUNT + 3 and receipt_counts(store) == (4, 4)
    assert len([sql for sql in ran if "DELETE FROM seen_trade_receipts" in sql]) == 1
    late_trade(store)


def test_a_cleanup_looks_at_no_file_while_it_holds_up_live_prices(open_store, monkeypatch):
    store, looked = open_store(CollectorStore), []
    finish_backfill(store)
    archive_first_market(store)
    for name in ("exists", "open"):
        def look(file, *args, real=getattr(Path, name), **options):
            looked.append(store._conn.in_transaction)
            return real(file, *args, **options)
        monkeypatch.setattr(Path, name, look)
    assert drop_archived_receipts(store) == COUNT + 2
    assert looked and not any(looked)


@pytest.mark.parametrize("pause,all_of_the_old_game,removed", [(0, True, 0), (0, False, COUNT + 2), (1, False, COUNT + 2)])
def test_a_cleanup_does_not_hide_a_receipt_that_another_program_deleted(open_store, monkeypatch, pause, all_of_the_old_game, removed):
    """That happens right before the cleanup or in its first pause. The next start must still find the difference."""
    store, moments = started_with_history(open_store, CollectorStore), itertools.count()
    real = store._is_in_place

    def deletes():
        if next(moments) == pause:
            with closing(sqlite3.connect(store.db_path)) as db:
                db.execute("DELETE FROM seen_trade_receipts WHERE trade_id = 'first' OR ? AND ticker = ?", (all_of_the_old_game, TICKER))
                db.commit()

    monkeypatch.setattr(store, "_is_in_place", lambda key: deletes() or real(key) and not all_of_the_old_game)
    pauses(monkeypatch, deletes)
    assert drop_archived_receipts(store) == removed
    with closing(CollectorStore(store.db_path)) as again:
        start(again)
        assert again._conn.execute("SELECT 1 FROM seen_trade_receipts WHERE trade_id = 'first'").fetchone()


def test_two_programs_do_not_make_each_other_count_all_receipts_in_every_step(open_store, monkeypatch):
    """The command that imports a research package cleans up too, while the recorder saves live trades."""
    store, games = open_store(CollectorStore), [f"KX-OLD-{i}" for i in range(5)]
    finish_backfill(store)
    archive_first_market(store)
    for game in games:
        store.upsert_markets([dict(ticker=game, close_time=utc_iso(CLOSE), status="finalized")])
        store.insert_public_trades([trade(f"{game}-{i}", game) for i in range(150)])
        finalize(store, [f"{game}-{i}" for i in range(150)], ticker=game)
    with closing(CollectorStore(store.db_path)) as recorder:
        new_trade(store, "n0")
        counts = {store: 0, recorder: 0}
        for one in counts:
            one._conn.set_trace_callback(lambda sql, one=one: counts.update(
                {one: counts[one] + (sql == "SELECT COUNT(*) FROM seen_trade_receipts")}))
        names = itertools.count(1)
        pauses(monkeypatch, lambda: new_trade(recorder, f"n{next(names)}"))
        assert drop_archived_receipts(store) == COUNT + 2 + 5 * 150 and next(names) > 1
        new_trade(recorder, "last")
        assert max(counts.values()) <= 2
        saved, real = receipt_counts(store)
        assert saved == real


def test_a_receipt_that_cannot_be_deleted_still_counts(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    archive_first_market(store)
    store._conn.execute("CREATE TEMP TRIGGER keep BEFORE DELETE ON main.seen_trade_receipts WHEN OLD.trade_id = 'a0005' "
                        "BEGIN SELECT RAISE(IGNORE); END")
    assert drop_archived_receipts(store) == COUNT + 1 and receipt_counts(store) == (5, 5)


def test_a_cleanup_never_saves_a_live_batch_that_is_not_finished(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    archive_first_market(store)
    before = dump(store)

    def refused():
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            drop_archived_receipts(store)
        return dump(store) == before

    def batch():
        yield trade("n1", OTHER)
        assert refused()
        yield trade("n2", OTHER)
    broken_batch_undone(store)
    broken_batch(store)
    assert refused()
    store._conn.rollback()
    assert store.insert_public_trades(batch()) == 2
    assert drop_archived_receipts(store) == COUNT + 2 and receipt_counts(store) == (6, 6)


@pytest.mark.parametrize("command", ["SELECT 1", "ANALYZE"])
def test_looking_for_old_receipts_does_not_read_every_receipt(open_store, command):
    """The base store's lookup took seven seconds on a long history."""
    store = open_store(CollectorStore)
    with store._lock:
        store._conn.executemany(
            "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc) VALUES (?, ?, ?)",
            ((f"old-{i:06d}", TICKER, utc_iso(OPEN)) for i in range(100_000)))
        store._conn.execute("DELETE FROM public_trades")
        store._conn.execute("UPDATE observed_markets SET trades_exported_and_pruned = 1")
        store._conn.commit()
        store._conn.execute(command)
    thousands = []  # SQLite calls this once for every 1,000 steps of its work.
    store._read_conn.set_progress_handler(lambda: thousands.append(1), 1000)
    assert store.prune_cold_trade_receipts(parquet_dir(store), now_override=CLOSE) == 0
    assert len(thousands) < 20


def test_old_statistics_do_not_slow_down_an_archive_or_a_cleanup(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    with store._lock:
        store._conn.executemany(
            "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc) VALUES (?, ?, ?)",
            ((f"old-{i:06d}", OTHER, utc_iso(OPEN)) for i in range(100_000)))
        store._conn.commit()
        set_statistics(store, rows=10, alike=10)
    thousands = []  # SQLite calls this once for every 1,000 steps of its work.
    store._conn.set_progress_handler(lambda: thousands.append(1), 1000)
    assert finalize(store, prune=False) == 0 and len(thousands) < 50
    assert clear_old_receipts(store) == COUNT + 2
    assert len(thousands) < 200


@pytest.mark.parametrize("late", [0, 5000])
def test_receipts_that_stay_do_not_slow_down_a_cleanup(open_store, monkeypatch, late):
    """Corrected ones stay, and those of late trades that come in the first pause. No step may pass over all of them again."""
    store, came = open_store(CollectorStore), []
    finish_backfill(store)
    archive_first_market(store)
    with store._lock:
        store._conn.executemany("INSERT INTO seen_trade_receipts VALUES (?, ?, ?, ?)", (
            (f"old-{i:05d}", TICKER, utc_iso(OPEN), int(i < 20_000)) for i in range(21_000)))
        store._conn.commit()
    thousands = []  # SQLite calls this once for every 1,000 steps of its work.

    def watch():
        store._conn.set_progress_handler(lambda: thousands.append(1), 1000)

    def pause():
        if not came:
            store._conn.set_progress_handler(None, 0)
            came.append(store.insert_public_trades([trade(f"late-{i}") for i in range(10, 10 + late)]))
            watch()

    pauses(monkeypatch, pause)
    watch()
    assert drop_archived_receipts(store) == COUNT + 2 + 1000 and came == [late]
    assert len(thousands) < 300


def damaged_copy(archive, sha256):
    """A sudden stop left it. It has the first name of the good archive next to it."""
    archive.with_name(f"{archive.name}.gen_committed.{sha256[:16]}").write_bytes(b"damaged")


def test_the_same_old_receipts_go_as_in_the_base_store(open_store):
    """The first five games can lose their receipts. Every other game has one reason to keep them."""
    old, limit = utc_iso(CLOSE - timedelta(seconds=1)), utc_iso(CLOSE)
    game = dict(closed=old, archived=1, listed=True, file=True, other=False, kept=(0, 0, 0), late=False, copy=False)
    games = {
        "KX-GOES": {}, "KX ODD:NAME": {}, "KX-DAMAGED-COPY": dict(copy=True), "KX-GOES-EXCEPT-ONE": dict(kept=(0, 1, 0)),
        "KX-OTHER-FILE": dict(other=True, kept=(1, 0, 0)),
        "KX-AT-THE-LIMIT": dict(closed=limit), "KX-NO-CLOSE": dict(closed=None), "KX-BAD-CLOSE": dict(closed="soon"),
        "KX-NOT-ARCHIVED": dict(archived=0), "KX-NOT-LISTED": dict(listed=False), "KX-NO-FILE": dict(file=False),
        "KX-HAS-A-LATE-TRADE": dict(late=True), "KX-ONLY-CORRECTED": dict(kept=(1, 1, 1)),
    }
    stores = open_store(OperationalStore), open_store(CollectorStore)
    for store in stores:
        finish_backfill(store)
        for ticker, change in games.items():
            this = game | change
            file = parquet_dir(store) / f"trades_by_market/{storage._safe_segment(ticker)}.parquet"
            store.upsert_markets([dict(ticker=ticker, close_time=this["closed"], status="finalized")])
            if this["late"]:
                store.insert_public_trades([trade(f"{ticker}-late", ticker)])
            if this["listed"]:
                store.record_parquet_manifest(dataset_key=f"trades_by_market/{file.name}", row_count=3, sha256=EMPTY)
            if this["file"]:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"not the one on record" if this["other"] else b"")
            if this["copy"]:
                damaged_copy(file, EMPTY)
            with store._lock:
                store._conn.execute("INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) VALUES (?, ?)", (ticker, old))
                store._conn.execute("UPDATE observed_markets SET trades_exported_and_pruned = ? WHERE ticker = ?",
                                    (this["archived"], ticker))
                store._conn.executemany("INSERT INTO seen_trade_receipts VALUES (?, ?, ?, ?)", (
                    (f"{ticker}-{i}", ticker, old, kept) for i, kept in enumerate(this["kept"])))
                store._conn.commit()
        new_trade(store, "n1")  # It also saves the right total.
        assert store.prune_cold_trade_receipts(parquet_dir(store), now_override=CLOSE + timedelta(hours=12)) == 13
    base, fast = stores
    assert dump(base) == dump(fast)
    kept = {row[0] for row in fast._conn.execute("SELECT DISTINCT ticker FROM seen_trade_receipts")}
    assert kept == {TICKER, OTHER, *games} - {"KX-GOES", "KX ODD:NAME", "KX-DAMAGED-COPY"}


@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
@pytest.mark.parametrize("damaged", ["{", "[" * 200_000], ids=["cut short", "nested too deep"])
def test_a_damaged_backfill_record_does_not_stop_trades(open_store, kind, damaged):
    store = open_store(kind)
    finish_backfill(store)
    with store._lock:
        store._conn.execute("UPDATE system_kv_state SET value_json = ? WHERE state_key = ?",
                            (damaged, storage.BACKFILL_STATE_KV_KEY))
        store._conn.commit()
    new_trades(store)
    assert not store._conn.in_transaction
    kind(store.db_path).close()  # It does not stop a start either.


@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
def test_waiting_for_the_lock_does_not_move_the_receive_time(open_store, monkeypatch, kind):
    """The REST poller sends no receive time, so the store must take the time before it waits."""
    store = open_store(kind)
    clock = [CLOSE]

    class SlowLock:
        real = store._lock

        def __enter__(self):
            clock[0] = CLOSE + timedelta(seconds=2)
            return self.real.__enter__()

        def __exit__(self, *error):
            return self.real.__exit__(*error)

    for module in (storage, archive_store):
        monkeypatch.setattr(module, "utc_iso", lambda at=None: utc_iso(at or clock[0]))
    store._lock = SlowLock()
    unstamped = trade("slow", "KXBTC15M-26DEC190545-45")
    del unstamped["received_at_utc"]
    store.insert_public_trades([unstamped])
    assert "received_at_utc" not in unstamped
    for column, table in (("first_received_at_utc", "seen_trade_receipts"), ("received_at_utc", "public_trades"),
                          ("first_seen_utc", "observed_markets")):
        [row] = store._conn.execute(f"SELECT {column} FROM {table} WHERE ticker = ?", (unstamped["ticker"],))
        assert row[0] == utc_iso(CLOSE)


@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
def test_a_batch_may_reuse_one_dictionary(open_store, kind):
    store = open_store(kind)

    def batch():
        reused = {}
        for name in ("r1", "r2"):
            reused.update(trade(name, OTHER))
            yield reused
    assert store.insert_public_trades(batch()) == 2


def test_a_killed_recorder_leaves_the_right_total(open_store, tmp_path):
    store = open_store(CollectorStore)
    finish_backfill(store)
    new_trades(store)
    with pytest.raises(KeyError):
        store.insert_public_trades([trade("m1", OTHER), dict(trade_id="m2", ticker=OTHER)])
    assert store._conn.in_transaction
    # Copying the open files in the middle of a save is what a sudden stop leaves behind.
    copy = tmp_path / "copy" / "state" / "lab.sqlite3"
    shutil.copytree(store.db_path.parent, copy.parent)
    with closing(CollectorStore(copy)) as again:
        saved, real = receipt_counts(again)
        assert saved == real == COUNT + 8
        again.insert_public_trades([trade("after", OTHER), trade("n1", OTHER)])
        assert receipt_counts(again) == (real + 1, real + 1)


def test_neither_new_trades_nor_a_cleanup_count_the_receipts_again(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    ran = []
    store._conn.set_trace_callback(ran.append)
    for i in range(5):
        new_trade(store, f"live-{i}")
    # A cleanup leaves gaps in the row numbers, but it knows how many.
    assert clear_old_receipts(store) == COUNT + 2
    for i in range(5):
        new_trade(store, f"later-{i}")
    store._conn.set_trace_callback(None)
    assert ran and not [sql for sql in ran if re.search(r"COUNT\(.*seen_trade_receipts", sql)]
    assert receipt_counts(store) == (14, 14)


# --- Starting while trades arrive ---

def start(store):
    """What the first export after a start does about the receipts."""
    store.backfill_seen_trade_receipts_from_parquet(
        parquet_dir(store), now_override=CLOSE + timedelta(minutes=20), force=False)
    return store._last_receipt_backfill_complete


@pytest.fixture
def opened(monkeypatch):
    """The names of the archives a start reads."""
    names, real = [], storage._stream_file_sha256
    for module in (storage, archive_store):
        monkeypatch.setattr(module, "_stream_file_sha256", lambda file: names.append(file.name) or real(file))
    return names


def started_with_history(open_store, kind):
    store = open_store(kind)
    forget_archive(store)
    finish_backfill(store)
    archive(store)
    return store


@pytest.mark.parametrize("waiting", [False, True])
def test_trades_that_arrive_during_a_start_open_no_archive(open_store, opened, monkeypatch, waiting):
    """The start compares a saved total with a real count. A trade between those two reads must not make them differ. It only
    opens an archive that still waits for its final name."""
    number, first = itertools.count(), started_with_history(open_store, CollectorStore)
    if waiting:
        late_trade(first)
        with monkeypatch.context() as patch:
            fail_to_name_the_archive(patch, 1)
            failed_export(first, minutes=15)
    with closing(CollectorStore(first.db_path)) as store:
        opened.clear()
        lock = store._read_lock
        store._read_conn.set_trace_callback(lambda sql: new_trade(store, f"during-{next(number)}"))
        assert start(store) and store._read_lock is lock
        assert next(number) > 1 and [".gen_committed." in name for name in opened] == [True] * waiting
        store._read_conn.set_trace_callback(None)
        new_trade(store, "after")  # Later reads are not stuck in the past.
        assert "after" in {row["trade_id"] for row in store.iter_market_public_trades(OTHER)}


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
def test_a_store_can_be_closed_during_a_start(open_store, monkeypatch, kind, before):
    """A repair can take many minutes, and its thread goes on when the recorder stops. It fails then, and leaves no lock behind."""
    store, closed = kind(started_with_history(open_store, kind).db_path), []
    store._conn.execute("UPDATE system_kv_state SET value_json = '{\"complete\":false}'")
    store._conn.commit()

    def exists(file, real=Path.exists):
        if not closed:
            closed.append(store.close())
        return real(file)

    monkeypatch.setattr(Path, "exists", exists)
    if before:
        closed.append(store.close())
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        start(store)
    assert closed == [None]
    again = threading.Thread(target=store.close, daemon=True)
    again.start()
    again.join(10)
    assert not again.is_alive()
    for connection in (store._conn, store._read_conn):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


class FailsOnce:
    """A connection on which one call fails, the first one, the second one and so on."""

    def __init__(self, connection, which):
        self._connection, self._left = connection, which

    def __getattr__(self, name):
        def call(*args):
            self._left -= 1
            if self._left == 0:
                raise sqlite3.OperationalError("synthetic")
            return getattr(self._connection, name)(*args)
        return call


@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
def test_an_error_at_a_start_does_not_keep_later_reads_in_the_past(open_store, monkeypatch, kind):
    """Another program saves a newer archive next, but cannot give it its final name. With an old record, the next export here
    would take it for a useless file and delete it."""
    parquet = pytest.importorskip("pyarrow.parquet")
    another_program = started_with_history(open_store, kind)
    for which in itertools.count(1):
        with closing(kind(another_program.db_path)) as store:
            real, errors = store._read_conn, []
            store._read_conn = FailsOnce(real, which)
            try:
                assert start(store)
            except sqlite3.OperationalError as error:
                errors.append(str(error))
            store._read_conn = real
            if not errors:
                break
            assert errors == ["synthetic"]
            new_trade(another_program, f"new-{which}", TICKER)
            with monkeypatch.context() as patch:
                fail_to_name_the_archive(patch, 99)
                failed_export(another_program, minutes=15)
            export(store, minutes=20)
            assert f"new-{which}" in parquet.read_table(archive_file(store)).column("trade_id").to_pylist()
    assert which > 8


@pytest.mark.parametrize("it_works", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_a_start_does_the_same_with_a_waiting_archive_as_the_base_store(open_store, monkeypatch, late, it_works):
    """Any look at the file and any attempt to rename it can fail on its own. One more could change what the start finds."""
    ends = []
    for kind in (OperationalStore, CollectorStore):
        store, did = open_store(OperationalStore), []
        forget_archive(store)
        finish_backfill(store)
        if late:
            archive(store)
            late_trade(store)
        with monkeypatch.context() as patch:
            fail_to_name_the_archive(patch, 1 if it_works else 99)
            failed_export(store, minutes=15)
            for name in ("open", "replace"):
                def do(file, *args, name=name, real=getattr(Path, name), **options):
                    did.append((name, file.name.split(".gen_committed.")[0], ".gen_committed." in file.name))
                    return real(file, *args, **options)
                patch.setattr(Path, name, do)
            with closing(kind(store.db_path)) as again:
                ends.append((start(again), did, dump(again)))
    assert ends[0] == ends[1] and ends[0][1]


def test_an_empty_archive_without_a_file_is_no_difference(open_store, opened):
    with closing(CollectorStore(started_with_history(open_store, CollectorStore).db_path)) as store:
        store.record_parquet_manifest(dataset_key="trades_by_market/EMPTY.parquet", row_count=0, sha256="x")
        opened.clear()
        assert start(store) and opened == []


def cannot_be_read(archive, sha256):
    archive.with_name(f"{archive.name}.gen_committed.{sha256[:16]}").mkdir()


@pytest.mark.parametrize("beside", [damaged_copy, cannot_be_read])
def test_a_useless_file_next_to_an_archive_changes_nothing(open_store, opened, monkeypatch, beside):
    """A start looks at it, in case an export could not give it its final name, and reads no archive, also when trades arrive.
    A cleanup reads the archive of its market once, not again for every step."""
    number = itertools.count()
    with closing(CollectorStore(started_with_history(open_store, CollectorStore).db_path)) as store:
        beside(archive_file(store), store.get_parquet_manifest(KEY)["sha256"])
        opened.clear()
        pauses(monkeypatch, lambda: None)
        store._read_conn.set_trace_callback(lambda sql: new_trade(store, f"during-{next(number)}"))
        assert start(store) and len(opened) == 1 and ".gen_committed." in opened[0]
        store._read_conn.set_trace_callback(None)
        assert drop_archived_receipts(store) == COUNT + 2 and opened[1:] == [archive_file(store).name]


def fail_to_name_the_archive(monkeypatch, failures, name=f"{TICKER}.parquet"):
    """An export writes an archive under its first name, saves its record and then gives it its final name.

    That fails the first few times, or at these attempts.
    """
    real, attempts = Path.replace, []
    failing = range(1, failures + 1) if isinstance(failures, int) else failures

    def replace(file, target):
        if file.parent.name == "trades_by_market" and file.name.startswith(name) and ".gen_committed." in file.name:
            attempts.append(file)
            if len(attempts) in failing:
                raise PermissionError("synthetic")
        return real(file, target)

    monkeypatch.setattr(Path, "replace", replace)
    return attempts


def failed_export(store, minutes):
    late = CLOSE + timedelta(minutes=minutes)
    assert ParquetAnalytics(parquet_dir(store)).export_all(store, now_override=late)["export_errors"] != []


@pytest.mark.parametrize("failures,counted", [(1, 0), (2, 0), (3, 1)])
def test_a_late_trade_while_its_archive_has_no_final_name(open_store, opened, monkeypatch, failures, counted):
    """The file in the final place is the older one, without the late trade. A start tries twice to put the new one there.
    If both fail, the base store removes the old receipts all the same, and a repeat of the trade counts again."""
    ends = []
    for kind in (OperationalStore, CollectorStore):
        store = started_with_history(open_store, kind)
        store.insert_public_trades([trade("late-3")])
        with monkeypatch.context() as patch:
            attempts = fail_to_name_the_archive(patch, failures)
            failed_export(store, minutes=15)
            with closing(kind(store.db_path)) as again:
                opened.clear()
                export(again, minutes=13 * 60)  # The receipts of this market can go now.
                assert set(opened) <= {attempts[0].name, archive_file(store).name}  # The other archive is not read.
                assert again.insert_public_trades([trade("late-3")]) == counted
                export(again, minutes=13 * 60 + 5)
                assert not list(archive_file(store).parent.glob("*.gen_committed.*"))
                assert again.insert_public_trades([trade("late-3")]) == 0
                ends.append((left(again), receipt_counts(again), again.get_db_stats()["public_trades_total"], len(attempts)))
    assert ends[0] == ends[1]


def housekeeping(store, export):
    """One pass of a recorder with the fair-value strategy. Return the errors it reports."""
    config = LabConfig(data_dir=parquet_dir(store).parent, research_dir=None, auth_enabled=False)
    config.ensure_directories()
    with closing(RawEventWriter(config.raw_dir, "test")) as raw:
        recorder = PublicRestCollector(config=config, store=store, raw_writer=raw, client=None, session_id="test",
                                       parquet_analytics=SimpleNamespace(export_all=export))
        recorder.coordinator = SimpleNamespace(policy=FAIR_VALUE_SETTLEMENT_POLICY)
        asyncio.run(recorder._run_maintenance_async())
    return [e["message"] for e in store.get_recent_health_events(limit=50) if e["event_type"] == "background_maintenance_error"]


def test_housekeeping_tries_a_second_time_to_give_an_archive_its_final_name(open_store, monkeypatch):
    """The replay report did that after every export. The recorder leaves that report out now."""
    store = started_with_history(open_store, CollectorStore)
    late_trade(store)
    exporter = ParquetAnalytics(parquet_dir(store))
    attempts = fail_to_name_the_archive(monkeypatch, 1)
    assert housekeeping(store, lambda store: exporter.export_all(store, now_override=CLOSE + timedelta(minutes=15))) == []
    assert len(attempts) == 2 and not list(archive_file(store).parent.glob("*.gen_committed.*"))
    assert store.insert_public_trades([trade("late-3")]) == 0


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("stuck", [TICKER, OTHER])
def test_an_archive_that_cannot_get_its_final_name_does_not_stop_the_others(open_store, monkeypatch, stuck, damaged):
    store, folder = open_store(CollectorStore), None
    for ticker in (TICKER, OTHER):
        put_in_place(store, ticker=ticker)
        file = parquet_dir(store) / f"trades_by_market/{ticker}.parquet"
        file.rename(file.with_name(f"{file.name}.gen_committed.{EMPTY[:16]}"))
        folder = file.parent
    without_record = {"KX-NEXT.parquet.gen_committed.0123456789abcdef", ".gen_committed.copy.parquet.gen_committed.0123456789abcdef"}
    for name in without_record:
        (folder / name).touch()

    def replace(file, target, real=Path.replace):
        if file.name.startswith(stuck):
            raise PermissionError("synthetic")
        return real(file, target)

    if damaged:
        (folder / f"{stuck}.parquet.gen_committed.{EMPTY[:16]}").write_bytes(b"damaged")
        expected = f"RuntimeError: Archive {stuck}.parquet is missing, and its waiting copy does not match its record"
    else:
        monkeypatch.setattr(Path, "replace", replace)
        expected = "PermissionError: synthetic"
    assert housekeeping(store, lambda store: None) == [expected]
    [named] = {TICKER, OTHER} - {stuck}
    assert {file.name for file in folder.iterdir()} == {
        f"{named}.parquet", f"{stuck}.parquet.gen_committed.{EMPTY[:16]}", *without_record}


def late_archive_and_first_archive_of_a_running_game(store, patch):
    """Both wait for their final names over the restart, and after it."""
    archive(store)
    late_trade(store)
    new_trade(store, "n1", "KX-NEXT")
    fail_to_name_the_archive(patch, 99, "")
    failed_export(store, minutes=13 * 60)


def third_try_works(store, patch):
    """The first archive waits over the restart. The start tries twice in vain, so the repair cannot finish. Then it works,
    but not for the next archive, with the late trade."""
    fail_to_name_the_archive(patch, (1, 2, 3, 5))
    failed_export(store, minutes=10)
    late_trade(store)


@pytest.mark.parametrize("before", [late_archive_and_first_archive_of_a_running_game, third_try_works])
def test_a_late_trade_is_safe_until_the_repair_is_finished(open_store, monkeypatch, before):
    """The record of its archive gets lost. The file has to stay, because the trade is nowhere else."""
    parquet = pytest.importorskip("pyarrow.parquet")
    for kind in (OperationalStore, CollectorStore):
        store = open_store(OperationalStore)
        forget_archive(store)
        finish_backfill(store)
        with monkeypatch.context() as patch:
            before(store, patch)
            again = kind(store.db_path)
            exporter = ParquetAnalytics(parquet_dir(store))
            exporter.export_all(again, now_override=CLOSE + timedelta(minutes=13 * 60 + 5))
        with closing(again):
            with again._lock:
                again._conn.execute("DELETE FROM parquet_export_manifest WHERE dataset_key = ?", (KEY,))
                again._conn.commit()
            assert again.insert_public_trades([trade("late-4")]) == 1
            for minutes in (10, 15):
                exporter.export_all(again, now_override=CLOSE + timedelta(minutes=13 * 60 + minutes))
            found = set(left(again))
            for file in archive_file(store).parent.glob(f"{TICKER}.parquet*"):
                found |= set(parquet.read_table(file).column("trade_id").to_pylist())
            assert {"a0001", "late-3", "late-4"} <= found, kind


def test_a_start_goes_on_repairing_a_game_that_only_has_an_archive_without_its_final_name(open_store, monkeypatch):
    """An older version removed its trades already. If a receipt gets lost now, the repair is all that puts the total right."""
    totals = []
    for kind in (OperationalStore, CollectorStore):
        store = open_store(OperationalStore)
        forget_archive(store)
        finish_backfill(store)
        with closing(kind(store.db_path)) as again:
            exporter = ParquetAnalytics(parquet_dir(store))
            with monkeypatch.context() as patch:
                fail_to_name_the_archive(patch, 99)
                failed_export(store, minutes=13 * 60)
                assert left(store) == [] and not archive_file(store).exists()
                export(again, 13 * 60 + 5, exporter)
                lose_a_receipt(store)
                assert again.insert_public_trades([trade("a0005", second=5)]) == 1
            export(again, 13 * 60 + 10, exporter)
            assert archive_file(store).exists() and left(again) == []
            totals.append(again.get_db_stats()["public_trades_total"])
    assert totals == [COUNT + 6, COUNT + 6]


@pytest.mark.parametrize("before", [forget_archive, export])
def test_a_stop_before_an_archive_is_saved_loses_nothing(open_store, monkeypatch, before):
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    forget_archive(store)
    finish_backfill(store)
    before(store)
    real = OperationalStore._upsert_manifest_cur

    def stop(cur, *, dataset_key, **values):
        if dataset_key == KEY:
            raise KeyboardInterrupt("synthetic")
        real(cur, dataset_key=dataset_key, **values)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_upsert_manifest_cur", stop)
        with pytest.raises(KeyboardInterrupt):
            export(store, minutes=15)
    store._conn.rollback()
    assert len(left(store)) == COUNT + 2
    with closing(CollectorStore(store.db_path)) as again:
        assert again.insert_public_trades([trade("a0001"), trade("late-3")]) == 1
        archive(again, minutes=20)
        assert parquet.read_metadata(archive_file(store)).num_rows == again.get_parquet_manifest(KEY)["row_count"] == COUNT + 3
        assert left(again) == [] and again.get_db_stats()["public_trades_total"] == COUNT + 7


def test_nothing_slow_comes_between_a_late_archive_and_its_final_name(open_store):
    """A repeated trade would count as new until then."""
    store, ran = started_with_history(open_store, CollectorStore), []
    late_trade(store)
    store._read_conn.set_trace_callback(ran.append)
    assert finalize(store, ["late-3"]) == 1 and not [sql for sql in ran if "wal_checkpoint" in sql] and log_limit(store) == 1000


def test_a_new_trade_does_not_hide_a_real_difference(open_store, opened):
    """Every new trade saves a fresh total. A start must notice the missing receipt first, and remember it until the repair."""
    store = started_with_history(open_store, CollectorStore)
    lose_a_receipt(store)
    with closing(CollectorStore(store.db_path)) as stopped_before_its_first_export:
        new_trade(stopped_before_its_first_export, "n1")
    with closing(CollectorStore(store.db_path)) as again:
        opened.clear()
        new_trade(again, "n2")
        assert start(again) and opened != []
        assert again._conn.execute("SELECT 1 FROM seen_trade_receipts WHERE trade_id = 'a0005'").fetchone()
        saved, real = receipt_counts(again)
        assert saved == real


def test_a_trade_from_another_program_during_a_start_is_no_difference(open_store, monkeypatch):
    """The start reads the saved total, then counts. Another program must not save a trade in between."""
    running = started_with_history(open_store, CollectorStore)
    real = CollectorStore._count_receipts_cur
    saving = threading.Thread(target=new_trade, args=(running, "between"), daemon=True)

    def count(store, cur):
        if store is not running and saving.ident is None:
            saving.start()
            saving.join(0.5)
        return real(store, cur)

    monkeypatch.setattr(CollectorStore, "_count_receipts_cur", count)
    with closing(CollectorStore(running.db_path)) as store:
        saving.join(10)
        saved, counted = receipt_counts(store)
        assert not saving.is_alive() and saved == counted and start(store)


def lose_a_receipt(store, name="a0005"):
    with closing(sqlite3.connect(store.db_path)) as db:
        db.execute("DELETE FROM seen_trade_receipts WHERE trade_id = ?", (name,))
        db.commit()


def lose_the_listing(store):
    forget_archive(store)
    assert store.insert_public_trades([trade("late-3")]) == 1


def never_finished(store):
    with store._lock:
        store._conn.execute("UPDATE system_kv_state SET value_json = '{\"complete\":false}'")
        store._conn.commit()


@pytest.mark.parametrize("already_open", [False, True])
@pytest.mark.parametrize("change", [lose_a_receipt, lose_the_file, lose_the_listing, never_finished])
def test_a_real_difference_at_a_start_is_repaired_as_in_the_base_store(open_store, opened, change, already_open):
    results = []
    for kind in (OperationalStore, CollectorStore):
        store = started_with_history(open_store, kind)
        if not already_open:
            change(store)
        with closing(kind(store.db_path)) as again:
            if already_open:
                change(store)
            opened.clear()
            results.append((start(again), sorted(opened), dump(again)))
    assert results[0] == results[1] and results[0][1]


@pytest.mark.parametrize("kind", [OperationalStore, CollectorStore])
def test_a_repair_sees_what_is_saved_while_it_runs(open_store, monkeypatch, kind):
    """Only the comparison at its start sees one moment. A trade of an old game that is corrected while its archive is
    read has a receipt again, and must not count twice."""
    store = open_store(kind)
    forget_archive(store)
    finish_backfill(store)
    archive(store, minutes=13 * 60)  # Late enough for the receipts to go too.
    total, corrections = store.get_db_stats()["public_trades_total"], [corrected_trade]

    def read(file, real=storage._stream_file_sha256):
        while corrections:
            corrections.pop()(store)
        return real(file)

    monkeypatch.setattr(storage, "_stream_file_sha256", read)
    store.backfill_seen_trade_receipts_from_parquet(parquet_dir(store), now_override=CLOSE + timedelta(days=1))
    assert corrections == [] and store._last_receipt_backfill_complete
    assert store.get_db_stats()["public_trades_total"] == total


def test_a_start_goes_on_with_a_repair_that_was_stopped(open_store, tmp_path, opened):
    """The base store saves its repair in parts. After a stop, a new trade saves a total that fits, which must not look like the end."""
    store = open_store(CollectorStore)
    forget_archive(store)
    finish_backfill(store)
    archive(store, minutes=13 * 60)  # Late enough for the receipts to go too.
    late_trade(store)
    store.record_parquet_manifest(dataset_key="trades_by_market/GONE.parquet", row_count=1, sha256="x")
    copy = tmp_path / "copy"

    def look(sql):
        with closing(sqlite3.connect(store.db_path)) as db:
            [receipts] = db.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()
        if receipts > 5 and not copy.exists():
            shutil.copytree(parquet_dir(store).parent, copy)

    with closing(CollectorStore(store.db_path)) as again:
        again._conn.set_trace_callback(look)
        assert receipt_counts(again) == (5, 5) and not start(again)
        again._conn.set_trace_callback(None)
    with closing(CollectorStore(copy / "state" / store.db_path.name)) as stopped:
        stopped._conn.execute("DELETE FROM parquet_export_manifest WHERE dataset_key LIKE '%GONE%'")
        stopped._conn.commit()
        new_trade(stopped, "n1")
        opened.clear()
        assert start(stopped) and opened != []
        assert receipt_counts(stopped) == (COUNT + 8, COUNT + 8)
