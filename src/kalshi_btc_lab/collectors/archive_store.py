"""The collector's store. It saves and clears trades with less delay to live prices."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ..storage import OperationalStore
from ..time_utils import utc_iso

# One primary-key lookup per trade. The plus sign keeps SQLite off the ticker index, which
# would scan every trade left in the market again and again while holding the shared lock.
PRUNE_TRADE = "DELETE FROM public_trades WHERE trade_id = ? AND +ticker = ?"

# Once the receipt backfill is complete, each batch with a new trade recounts every receipt kept, inside
# the live price loop. A busy day's list does not fit in SQLite's own 2 MB cache, so each count read the
# file again. A list that outgrows this cache is slow again, so it has room for about 3 million receipts.
# It only grows as it is used.
WRITE_CACHE_MB = 128


class CollectorStore(OperationalStore):
    """Same data, schema and guarantees as the base store. Only the delete and the memory used differ."""

    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path)
        self._conn.execute(f"PRAGMA cache_size=-{WRITE_CACHE_MB * 1024}")  # A negative size is in KiB.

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
