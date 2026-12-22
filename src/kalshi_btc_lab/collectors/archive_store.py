"""The collector's store. It saves and clears trades with less delay to live prices."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import threading

from ..storage import BACKFILL_STATE_KV_KEY, OperationalStore
from ..time_utils import utc_iso

# One primary-key lookup per trade. The plus sign keeps SQLite off the ticker index, which
# would scan every trade left in the market again and again while holding the shared lock.
PRUNE_TRADE = "DELETE FROM public_trades WHERE trade_id = ? AND +ticker = ?"


class CollectorStore(OperationalStore):
    """Same data, schema and guarantees as the base store. Only the delete and the receipt count work differently."""

    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path)
        self._this_thread = threading.local()
        # How many row numbers in seen_trade_receipts have no receipt. A temporary table is private to this
        # connection, and a save that is rolled back also undoes what it wrote here.
        self._conn.execute("CREATE TEMP TABLE receipt_gaps (gaps INTEGER NOT NULL, data_version INTEGER NOT NULL)")

    def prune_cold_trade_receipts(self, parquet_dir: Path, *, now_override: datetime | None = None) -> int:
        self._this_thread.removing = True
        try:
            return super().prune_cold_trade_receipts(parquet_dir, now_override=now_override)
        finally:
            self._this_thread.removing = False

    def _sync_persisted_backfill_receipt_count_cur(self, cur: sqlite3.Cursor, now_utc: str) -> None:  # type: ignore[override]
        """Save the number of receipts, as the base store does, without counting them all for every new trade.

        This runs inside the live price loop, and a busy day keeps millions of receipts. SQLite gives each new
        receipt the next row number, so the total is the last number minus the gaps. New receipts leave no gap.
        A cleanup does, and another program might, so the next new trade then does one real count.
        """
        if getattr(self._this_thread, "removing", False):
            cur.execute("DELETE FROM temp.receipt_gaps")
            super()._sync_persisted_backfill_receipt_count_cur(cur, now_utc)
            return
        row = cur.execute("SELECT value_json FROM system_kv_state WHERE state_key = ?", (BACKFILL_STATE_KV_KEY,)).fetchone()
        try:
            payload = json.loads(str(row[0])) if row else {}
        except Exception:
            return
        if not payload.get("complete"):
            return
        # This number changes when another connection writes to the database.
        version = cur.execute("PRAGMA data_version").fetchone()[0]
        last = cur.execute("SELECT MAX(rowid) FROM seen_trade_receipts").fetchone()[0] or 0
        known = cur.execute("SELECT gaps FROM temp.receipt_gaps WHERE data_version = ?", (version,)).fetchone()
        if known:
            total = last - known[0]
        else:
            total = cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0]
            cur.execute("DELETE FROM temp.receipt_gaps")
            cur.execute("INSERT INTO temp.receipt_gaps VALUES (?, ?)", (last - total, version))
        payload["hot_receipts_count"] = total
        cur.execute(
            "UPDATE system_kv_state SET value_json = ?, updated_at_utc = ? WHERE state_key = ?",
            (json.dumps(payload, separators=(",", ":")), now_utc, BACKFILL_STATE_KV_KEY),
        )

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
        """Record a verified archive and remove exactly its trades, all in one transaction."""
        if not prune:
            return super().finalize_market_trades_archive(
                ticker=ticker,
                dataset_key=dataset_key,
                row_count=row_count,
                sha256=sha256,
                verified_trade_ids=verified_trade_ids,
                prune=prune,
            )
        now = utc_iso()
        targets = [(trade_id, ticker) for trade_id in dict.fromkeys(verified_trade_ids)]
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                deleted = 0
                if targets:
                    cur.executemany(PRUNE_TRADE, targets)
                    deleted = max(0, cur.rowcount)
                cur.execute("UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?", (ticker,))
                self._upsert_manifest_cur(
                    cur,
                    dataset_key=dataset_key,
                    row_count=row_count,
                    sha256=sha256,
                    max_row_id=None,
                    pruned=True,
                    now_utc=now,
                )
                cur.execute(
                    "UPDATE seen_trade_receipts SET is_override = 0 WHERE ticker = ? AND is_override = 1", (ticker,)
                )
                self._conn.commit()
                self._cold_trade_receipt_cache.pop(ticker, None)
                return deleted
            except Exception:
                self._conn.rollback()
                raise
