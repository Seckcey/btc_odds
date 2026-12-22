"""The collector's faster archive cleanup must match the real base store exactly. Synthetic trades only."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3

import pytest

from kalshi_btc_lab import cli, storage
from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors import archive_store
from kalshi_btc_lab.collectors.archive_store import PRUNE_TRADE, CollectorStore
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso

OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
CLOSE = OPEN + timedelta(minutes=15)
TICKER, OTHER = "KXBTC15M-26DEC190515-15", "KXBTC15M-26DEC190530-30"
KEY = f"trades_by_market/{TICKER}.parquet"
COUNT = 1000  # More than two of the base store's batches of 450.
VERIFIED = [f"a{i:04d}" for i in range(COUNT)]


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
        return list(db.iterdump())


def left(store):
    return [t["trade_id"] for t in store.iter_market_public_trades(TICKER)]


def finalize(store, ids=VERIFIED, prune=True):
    return store.finalize_market_trades_archive(
        ticker=TICKER, dataset_key=KEY, row_count=len(ids), sha256="new", verified_trade_ids=ids, prune=prune)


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
    assert finalize(base, ids, prune) == finalize(fast, ids, prune) == (removed if prune else 0)
    # Rows, flags, receipts, counters and the manifest.
    assert dump(base) == dump(fast)
    assert base._cold_trade_receipt_cache == fast._cold_trade_receipt_cache == {OTHER: {"b1": "y"}}
    assert {"late-1", "late-2"} <= set(left(fast)) and len(left(fast)) == COUNT + 2 - (removed if prune else 0)
    assert len(fast.iter_market_public_trades(OTHER)) == 3
    assert fast.get_pruned_trade_tickers() == ({TICKER} if prune else set())
    manifest = fast.get_parquet_manifest(KEY)
    assert manifest["sha256"] == "new" and (manifest["pruned_at_utc"] is not None) == prune


@pytest.mark.parametrize("step", [
    "BEFORE DELETE ON main.public_trades WHEN OLD.trade_id = 'a0700'",
    "BEFORE UPDATE ON main.observed_markets",
    "BEFORE INSERT ON main.parquet_export_manifest",
    "BEFORE UPDATE ON main.seen_trade_receipts",
])
def test_a_failure_at_any_step_changes_nothing(open_store, step):
    base, fast = open_store(OperationalStore), open_store(CollectorStore)
    before = dump(fast)
    fast._conn.execute(f"CREATE TEMP TRIGGER fail {step} BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        finalize(fast)
    assert dump(fast) == before and not fast._conn.in_transaction
    assert fast.get_parquet_manifest(KEY)["sha256"] == "earlier" and TICKER in fast._cold_trade_receipt_cache
    # The next attempt completes as if nothing had happened.
    fast._conn.execute("DROP TRIGGER fail")
    assert finalize(fast) == finalize(base) == COUNT
    assert dump(fast) == dump(base)


def test_each_trade_is_found_by_its_own_id(open_store):
    store = open_store(CollectorStore)
    # Statistics can change SQLite's choice, so check with and without them.
    for command in ("SELECT 1", "ANALYZE"):
        store._conn.execute(command)
        [plan] = [row["detail"] for row in store._conn.execute("EXPLAIN QUERY PLAN " + PRUNE_TRADE, ("a0001", TICKER))]
        assert plan.startswith("SEARCH") and "(trade_id=?)" in plan and "ticker" not in plan


def test_real_export_keeps_every_trade_and_refuses_repeats(open_store, tmp_path):
    parquet = pytest.importorskip("pyarrow.parquet")
    store = open_store(CollectorStore)
    with store._lock:
        store._conn.execute("DELETE FROM parquet_export_manifest")
        store._conn.commit()
    hot = store.iter_market_public_trades(TICKER)
    status = ParquetAnalytics(tmp_path / "parquet").export_all(store, now_override=CLOSE + timedelta(minutes=10))
    assert status["export_errors"] == [] and left(store) == []
    archive, manifest = tmp_path / "parquet" / KEY, store.get_parquet_manifest(KEY)
    assert parquet.read_table(archive).to_pylist() == hot and len(hot) == manifest["row_count"] == COUNT + 2
    assert manifest["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert store.insert_public_trades([trade("a0001"), trade("late-1")]) == 0 and left(store) == []


@pytest.mark.parametrize("command", [cli.cmd_serve, cli.cmd_collect_once])
def test_collector_commands_use_it(tmp_path, monkeypatch, command):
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
    monkeypatch.setattr(cli, "RawEventWriter", stop)  # The step right after the store opens.
    config = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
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


def archive_first_market(store):
    finalize(store, VERIFIED + ["late-1", "late-2"])
    file = store.db_path.parent.parent / "parquet" / KEY
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch()


def drop_archived_receipts(store):
    """The recorder does this 12 hours after a market closes."""
    return store.prune_cold_trade_receipts(store.db_path.parent.parent / "parquet", now_override=CLOSE + timedelta(days=1))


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


def cleanup_in_the_middle_of_a_batch(store):
    archive_first_market(store)

    def batch():
        yield trade("n1", OTHER)
        assert drop_archived_receipts(store) == COUNT + 2
        yield trade("n2", OTHER)
    assert store.insert_public_trades(batch()) == 2


@pytest.mark.parametrize("step", [
    new_trades, repeats, earlier_receipt, cleanup, trade_from_the_archive_again, broken_batch, broken_batch_undone,
    failed_save, failed_cleanup, another_program_writes, same_trade_from_another_program_in_a_failed_save,
    cleanup_in_the_middle_of_a_batch,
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


def test_saving_trades_does_not_count_the_receipts_again(open_store):
    store = open_store(CollectorStore)
    finish_backfill(store)
    ran = []
    store._conn.set_trace_callback(ran.append)
    for i in range(5):
        store.insert_public_trades([trade(f"live-{i}", OTHER)])
    store._conn.set_trace_callback(None)
    assert ran and not [sql for sql in ran if re.search(r"COUNT\(.*seen_trade_receipts", sql)]
    # A cleanup leaves gaps in the row numbers, so it is followed by one real count.
    clear_old_receipts(store)
    store._conn.set_trace_callback(ran.append)
    for i in range(5):
        store.insert_public_trades([trade(f"later-{i}", OTHER)])
    store._conn.set_trace_callback(None)
    assert len([sql for sql in ran if re.search(r"COUNT\(.*seen_trade_receipts", sql)]) == 1
