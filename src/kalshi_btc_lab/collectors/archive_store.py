"""The collector's store. It saves and clears trades with less delay to live prices."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import threading
from time import sleep
from typing import Any

from ..storage import (
    BACKFILL_STATE_KV_KEY,
    TRADE_RECEIPT_HOT_RETENTION_HOURS,
    OperationalStore,
    _safe_segment,
    _stream_file_sha256,
)
from ..time_utils import parse_utc, utc_iso, utc_now

# These statements name their index. Left to choose, SQLite goes by its statistics, and if those are old it can read
# a whole table while live prices wait.
PRUNE_TRADES = "DELETE FROM public_trades INDEXED BY sqlite_autoindex_public_trades_1 WHERE trade_id IN ({}) AND ticker = ?"
LIST_ROWS = 450

RESET_OVERRIDES = """
UPDATE seen_trade_receipts INDEXED BY idx_seen_trades_tkr SET is_override = 0 WHERE ticker = ? AND is_override = 1
"""
LOST_RECEIPTS = """
SELECT trade_id, ticker, received_at_utc FROM public_trades t INDEXED BY idx_public_trades_ticker_created
WHERE ticker = :ticker AND NOT EXISTS (SELECT 1 FROM seen_trade_receipts s WHERE s.trade_id = t.trade_id)
"""

# Old receipts go in steps of this many rows, and then the lock is free for this long so live prices can be saved.
STEP_ROWS = 500
STEP_PAUSE_SECONDS = 0.01
LAST_ROW = 2**63 - 1  # No row can have a higher number.
STEP_END = """
SELECT rowid FROM seen_trade_receipts INDEXED BY idx_seen_trades_tkr WHERE ticker = ? AND rowid > ? ORDER BY rowid LIMIT 1 OFFSET ?
"""
REMOVE_RECEIPTS = """
DELETE FROM seen_trade_receipts INDEXED BY idx_seen_trades_tkr WHERE ticker = ? AND rowid > ? AND rowid <= ? AND is_override = 0
"""

# Starts from the few thousand markets. Starting from the receipts, as the base store does, reads millions of rows.
ARCHIVED_MARKETS_WITH_RECEIPTS = """
SELECT o.ticker, m.close_time
FROM observed_markets o
JOIN markets m ON m.ticker = o.ticker
WHERE o.trades_exported_and_pruned = 1
  AND m.close_time IS NOT NULL
  AND EXISTS (
    SELECT 1 FROM seen_trade_receipts s INDEXED BY idx_seen_trades_tkr WHERE s.ticker = o.ticker AND s.is_override = 0
  )
  AND NOT EXISTS (SELECT 1 FROM public_trades p WHERE p.ticker = o.ticker)
"""

# SQLite copies its log into the database file during the save that brings it to 1,000 pages, so that save takes longer.
# A game's archive writes about 100 pages for 1,000 trades. It raises the limit for its own save and copies the log
# right after it, while live prices go on.
LOG_PAGES, LONG_LOG_PAGES = 1_000, 50_000


def _archive_key(ticker: str) -> str:
    return f"trades_by_market/{_safe_segment(ticker)}.parquet"


class _SameMoment:
    """Stands in for the lock of the read connection. Everything read while it is held comes from the same moment.

    SQLite stays at one moment as long as a read is open, so one read stays open all the time. A transaction would do
    that too, but if it could not be ended, every later read would come from the past. Closing a read cannot fail.
    """

    def __init__(self, lock: Any, connection: sqlite3.Connection) -> None:
        self._lock, self._connection = lock, connection
        self._open_read: sqlite3.Cursor | None = None

    def __enter__(self) -> None:
        self._lock.acquire()
        try:
            self._open_read = self._connection.execute("SELECT 1 FROM sqlite_schema")
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, *error: object) -> None:
        self._open_read = None
        self._lock.release()


class CollectorStore(OperationalStore):
    """Same data, schema and guarantees as the base store. Its cleanups hold up live prices for less time."""

    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path)
        # How many row numbers in seen_trade_receipts have no receipt. A temporary table is private to this
        # connection, and a save that is rolled back also undoes what it wrote here.
        self._conn.execute("CREATE TEMP TABLE receipt_gaps (gaps INTEGER NOT NULL, data_version INTEGER NOT NULL)")
        # The price loop asks for open paper trades here. An export reads whole games on the shared connection.
        self._loop_lock = threading.Lock()
        self._loop_conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._loop_conn.row_factory = sqlite3.Row
        self._loop_conn.execute("PRAGMA query_only=ON;")
        with self._transaction() as cur:
            self._check_receipt_total_cur(cur)

    def close(self) -> None:
        with self._loop_lock:
            self._loop_conn.close()
        super().close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Cursor]:
        """Save everything done inside or nothing. This is an error while a live save is not finished: it is not ours to save."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def get_all_open_paper_episodes(self) -> list[dict[str, Any]]:
        """The price loop asks this every minute. It waits neither for an export nor for a save, and holds up no save."""
        with self._loop_lock:
            rows = self._loop_conn.execute(
                "SELECT * FROM paper_episodes WHERE state = 'open' ORDER BY opened_at_utc ASC"
            ).fetchall()
        episodes = [dict(row) for row in rows]
        for episode in episodes:
            episode["details"] = json.loads(episode.pop("details_json") or "{}")
        return episodes

    # --- Archiving a finished market ---

    def get_active_or_unpruned_observed_tickers(self, closed_before_utc: str | None = None) -> list[str]:
        """An export asks which markets to archive. Leave out those that are still running. Their trades stay in the database."""
        tickers = super().get_active_or_unpruned_observed_tickers(closed_before_utc)
        with self._read_lock:
            running = {
                str(row[0])
                for row in self._read_conn.execute("SELECT ticker FROM markets WHERE close_time > ?", (closed_before_utc,))
            }
        return [ticker for ticker in tickers if ticker not in running]

    def finalize_market_trades_archive(
        self,
        *,
        ticker: str,
        dataset_key: str,
        row_count: int,
        sha256: str,
        verified_trade_ids: Iterable[str],
        prune: bool,
    ) -> int:
        """Record a verified archive and remove exactly its trades, all in one transaction.

        The trades of a finished game leave only if the same archive is in the final place already. So the first export
        after its end just records the archive, and the next one removes the trades, unless something changed. Then
        nothing that goes wrong with the new file can lose them. The base store saves a running game every five minutes,
        so it has a file there by the end too.
        """
        now, ids, deleted, lost = utc_iso(), list(verified_trade_ids), 0, []
        with self._read_lock:
            [archived] = self._read_conn.execute(
                "SELECT MAX(trades_exported_and_pruned) FROM observed_markets WHERE ticker = ?", (ticker,)
            ).fetchone()
        prune = prune and bool(archived or self._is_in_place(dataset_key, sha256))
        whole_game = prune and not archived
        if whole_game:
            leaving = set(ids)
            with self._read_lock:
                lost = [tuple(row) for row in self._read_conn.execute(LOST_RECEIPTS, {"ticker": ticker}) if row[0] in leaving]
        try:
            with self._transaction() as cur:
                if whole_game:
                    cur.execute(f"PRAGMA wal_autocheckpoint = {LONG_LOG_PAGES}")
                if prune:
                    for start in range(0, len(ids), LIST_ROWS):
                        some = ids[start : start + LIST_ROWS]
                        deleted += cur.execute(PRUNE_TRADES.format(",".join("?" * len(some))), (*some, ticker)).rowcount
                    cur.execute("UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?", (ticker,))
                self._upsert_manifest_cur(
                    cur, dataset_key=dataset_key, row_count=row_count, sha256=sha256, max_row_id=None, pruned=prune, now_utc=now
                )
                cur.execute(RESET_OVERRIDES, (ticker,))
                if lost:
                    # A trade must not leave without a receipt. The base store finds a lost one in the archive of the
                    # running game. Receipts of other markets can be lost too. Notice that before the total is right again.
                    self._check_receipt_total_cur(cur)
                    cur.executemany(
                        "INSERT OR IGNORE INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc) VALUES (?, ?, ?)", lost
                    )
                    self._sync_persisted_backfill_receipt_count_cur(cur, now)
                self._cold_trade_receipt_cache.pop(ticker, None)
        finally:
            if whole_game:
                self._copy_log()
        return deleted

    def _is_in_place(self, key: str, sha256: str | None = None) -> bool:
        """Whether the archive on record is in its final place, and is this one if a checksum is given."""
        record = self.get_parquet_manifest(key)
        if not record or sha256 not in (None, record["sha256"]):
            return False
        with suppress(OSError):
            return _stream_file_sha256(self._parquet_dir / key) == record["sha256"]
        return False

    def _copy_log(self) -> None:
        """Raise nothing, because the archive may be saved by now. The last step of every export does this once more.

        If another read is in the way, SQLite copies the log after a later save.
        """
        with suppress(Exception), self._read_lock:
            self._read_conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        with suppress(Exception), self._lock:
            self._conn.execute(f"PRAGMA wal_autocheckpoint = {LOG_PAGES}")

    # --- Trade receipts ---

    def prune_cold_trade_receipts(self, parquet_dir: Path, *, now_override: datetime | None = None) -> int:
        """The last step of every export. Remove the receipts of archived markets that closed 12 hours ago, a few at a time."""
        self._parquet_dir = parquet_dir
        self._copy_log()
        now = now_override or utc_now()
        limit = now - timedelta(hours=TRADE_RECEIPT_HOT_RETENTION_HOURS)
        with self._read_lock:
            markets = self._read_conn.execute(ARCHIVED_MARKETS_WITH_RECEIPTS).fetchall()
        old = []
        for ticker, close_time in markets:
            closed, key = parse_utc(close_time), _archive_key(ticker)
            if closed and closed < limit and self.get_parquet_manifest(key) and (parquet_dir / key).exists():
                old.append(ticker)
        removed, after, last, rest, version = 0, 0, LAST_ROW, list(old), None
        while rest:
            # An archive with a late trade can still wait for its final name. If its record gets lost then, only a repeat
            # brings that trade back, and a receipt would refuse it. So no receipt may be left halfway. All go in one step,
            # as in the base store.
            in_steps = after or self._is_in_place(_archive_key(rest[0]))
            with self._transaction() as cur:
                before, version = version, self._data_version(cur)
                if self._known_gaps_cur(cur) is None or before not in (None, version):
                    # Another program saves too. After each step here it counts all receipts again, and after each of its
                    # saves this one does. So everything that is there now goes in one step, as in the base store. That
                    # program may also have deleted other receipts. Notice that before the total is right again.
                    self._check_receipt_total_cur(cur)
                    return removed + self._remove_receipts_cur(cur, old, 0, LAST_ROW, utc_iso(now))
                step = cur.execute(STEP_END, (rest[0], after, STEP_ROWS - 1)).fetchone() if in_steps else None
                end = min(step[0], last) if step else last
                removed += self._remove_receipts_cur(cur, rest[:1], after, end, utc_iso(now))
                after = end if end < last else 0
                # Late trades can still come, also for several markets at once. Their receipts get higher numbers than
                # this one, and stay until they are archived too.
                last = min(last, self._last_receipt_number(cur))
            if not after:
                del rest[0]
            sleep(STEP_PAUSE_SECONDS)
        return removed

    def _remove_receipts_cur(self, cur: sqlite3.Cursor, tickers: list[str], after: int, end: int, now_utc: str) -> int:
        """Remove the receipts in these rows, and keep the saved total right without counting the rest. Return how many."""
        last = self._last_receipt_number(cur)
        removed = sum(cur.execute(REMOVE_RECEIPTS, (ticker, after, end)).rowcount for ticker in tickers)
        gaps = removed - (last - self._last_receipt_number(cur))
        cur.execute("UPDATE temp.receipt_gaps SET gaps = gaps + ?", (gaps,))
        self._sync_persisted_backfill_receipt_count_cur(cur, now_utc)
        return removed

    @staticmethod
    def _last_receipt_number(cur: sqlite3.Cursor) -> int:
        return cur.execute("SELECT MAX(rowid) FROM seen_trade_receipts").fetchone()[0] or 0

    def _sync_persisted_backfill_receipt_count_cur(self, cur: sqlite3.Cursor, now_utc: str) -> None:  # type: ignore[override]
        """Save the number of receipts, as the base store does, without counting them all for every new trade.

        This runs inside the live price loop, and a busy day keeps millions of receipts. SQLite gives each new
        receipt the next row number, so the total is the last number minus the gaps. New receipts leave no gap,
        and a cleanup adds its own. Another program might leave some too, so after its writes this does one real count.
        """
        state = self._receipt_state(cur)
        if not state.get("complete"):
            return
        state["hot_receipts_count"] = self._count_receipts_cur(cur)
        cur.execute(
            "UPDATE system_kv_state SET value_json = ?, updated_at_utc = ? WHERE state_key = ?",
            (json.dumps(state, separators=(",", ":")), now_utc, BACKFILL_STATE_KV_KEY),
        )

    def _count_receipts_cur(self, cur: sqlite3.Cursor) -> int:
        last, gaps = self._last_receipt_number(cur), self._known_gaps_cur(cur)
        if gaps is None:
            gaps = last - cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0]
            cur.execute("DELETE FROM temp.receipt_gaps")
            cur.execute("INSERT INTO temp.receipt_gaps VALUES (?, ?)", (gaps, self._data_version(cur)))
        return last - gaps

    def _known_gaps_cur(self, cur: sqlite3.Cursor) -> int | None:
        """None after another program wrote to the database, until this one counts again."""
        row = cur.execute("SELECT gaps FROM temp.receipt_gaps WHERE data_version = ?", (self._data_version(cur),)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _data_version(cur: sqlite3.Cursor) -> int:
        """This number changes when another connection writes to the database."""
        return cur.execute("PRAGMA data_version").fetchone()[0]

    @staticmethod
    def _receipt_state(cur: sqlite3.Cursor) -> dict[str, Any]:
        """The base store's saved record of the receipts. Empty if it is missing or damaged."""
        row = cur.execute("SELECT value_json FROM system_kv_state WHERE state_key = ?", (BACKFILL_STATE_KV_KEY,)).fetchone()
        try:
            state = json.loads(row[0]) if row else {}
        except (ValueError, RecursionError):
            return {}
        return state if isinstance(state, dict) else {}

    # --- Starting ---

    def _check_receipt_total_cur(self, cur: sqlite3.Cursor) -> None:
        """Compare the saved total with the real one, before new trades save a fresh total and hide a difference.

        Then the next export reads every archive again. Until that is done, new trades save no total.
        """
        state, receipts = self._receipt_state(cur), self._count_receipts_cur(cur)
        if state.get("complete") and state.get("hot_receipts_count") != receipts:
            cur.execute(
                "UPDATE system_kv_state SET value_json = ? WHERE state_key = ?", ('{"complete":false}', BACKFILL_STATE_KV_KEY)
            )

    def backfill_seen_trade_receipts_from_parquet(
        self, parquet_dir: Path, *, now_override: datetime | None = None, force: bool = True
    ) -> int:
        """At a start, the base store compares the saved total with a real count. If they differ, it reads every archive again.

        It read the two at different moments. A trade in between made them differ, and reading every archive takes many
        minutes on a long history. Now both come from the same moment. Everything else is up to the base store.
        """
        lock = self._read_lock
        self._read_lock = _SameMoment(lock, self._read_conn)  # type: ignore[assignment]
        try:
            return super().backfill_seen_trade_receipts_from_parquet(parquet_dir, now_override=now_override, force=force)
        finally:
            self._read_lock = lock
