"""Per-market partitioned Parquet export and DuckDB analytical verification."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from .storage import OperationalStore, _safe_segment
from .time_utils import utc_iso, utc_now

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover - optional in lightweight local envs
    pa = None
    pq = None

try:
    import duckdb
except ImportError:  # pragma: no cover - optional in lightweight local envs
    duckdb = None


def _write_parquet_atomic(dest: Path, rows: list[dict[str, Any]]) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows)
    tmp_dest = dest.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp_dest, compression="zstd")
    tmp_dest.replace(dest)
    return dest.stat().st_size


class ParquetAnalytics:
    """Exports SQLite datasets into incremental per-market Parquet partitions and verifies with DuckDB."""

    def __init__(self, parquet_dir: Path) -> None:
        self.parquet_dir = parquet_dir
        self.books_dir = parquet_dir / "books_by_market"
        self.trades_dir = parquet_dir / "trades_by_market"
        self.parquet_dir.mkdir(parents=True, exist_ok=True)
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.trades_dir.mkdir(parents=True, exist_ok=True)

        self._last_static_signatures: dict[str, tuple[int, ...]] = {}
        self._finalized_tickers: set[str] = set()
        self.last_status: dict[str, Any] = {
            "pyarrow_available": pa is not None,
            "duckdb_available": duckdb is not None,
            "last_refresh_utc": None,
            "datasets": {},
        }

    def export_all(self, store: OperationalStore) -> dict[str, Any]:
        """Incrementally export static tables and per-market live book/trade partitions."""
        if pa is None or pq is None:
            self.last_status = {
                "pyarrow_available": False,
                "duckdb_available": duckdb is not None,
                "last_refresh_utc": utc_iso(),
                "datasets": {},
                "note": "pyarrow not installed; Parquet export skipped in this environment",
            }
            return self.last_status

        stats = store.get_db_stats()
        datasets: dict[str, Any] = {}

        # 1. Static / slowly changing tables: export only when row counts or settlement counts change
        settled_path = self.parquet_dir / "settled_markets.parquet"
        settled_sig = (stats["markets_total"], stats["markets_live_settled"])
        if self._last_static_signatures.get("settled_markets") != settled_sig or not settled_path.exists():
            rows = store.iter_table_rows("markets")
            size = _write_parquet_atomic(settled_path, rows) if rows else 0
            self._last_static_signatures["settled_markets"] = settled_sig
        else:
            size = settled_path.stat().st_size if settled_path.exists() else 0
        datasets["settled_markets.parquet"] = {"rows": stats["markets_total"], "bytes": size}

        candles_path = self.parquet_dir / "minute_candles_descriptive.parquet"
        candles_sig = (stats["minute_candles_descriptive_total"],)
        if self._last_static_signatures.get("candles") != candles_sig or not candles_path.exists():
            rows = store.iter_table_rows("minute_candles_descriptive")
            size = _write_parquet_atomic(candles_path, rows) if rows else 0
            self._last_static_signatures["candles"] = candles_sig
        else:
            size = candles_path.stat().st_size if candles_path.exists() else 0
        datasets["minute_candles_descriptive.parquet"] = {
            "rows": stats["minute_candles_descriptive_total"],
            "bytes": size,
        }

        # 2. Per-market partitioned live books and trades (O(1 market) RAM)
        closed_before = utc_iso(utc_now() - timedelta(seconds=120))
        closed_tickers = set(store.get_closed_observed_tickers(closed_before))
        pruned_tickers = store.get_pruned_trade_tickers()
        observed_tickers = store.get_observed_market_tickers()

        for ticker in observed_tickers:
            safe = _safe_segment(ticker)
            book_part = self.books_dir / f"{safe}.parquet"
            trade_part = self.trades_dir / f"{safe}.parquet"
            if (ticker in self._finalized_tickers or ticker in pruned_tickers) and (
                book_part.exists() or trade_part.exists()
            ):
                if ticker in closed_tickers:
                    self._finalized_tickers.add(ticker)
                continue

            book_rows = store.iter_market_book_observations(ticker)
            if book_rows:
                _write_parquet_atomic(book_part, book_rows)

            trade_rows = store.iter_market_public_trades(ticker)
            if trade_rows:
                _write_parquet_atomic(trade_part, trade_rows)

            if ticker in closed_tickers and (book_rows or trade_rows):
                if trade_rows:
                    if trade_part.exists() and pq.read_metadata(trade_part).num_rows == len(trade_rows):
                        if not book_rows or book_part.exists():
                            store.prune_exported_market_trades(ticker)
                            self._finalized_tickers.add(ticker)
                elif book_part.exists():
                    self._finalized_tickers.add(ticker)

        # Clean up legacy monolithic live parquet files if present
        for legacy_name in ("live_book_observations.parquet", "live_public_trades.parquet"):
            legacy_path = self.parquet_dir / legacy_name
            if legacy_path.exists():
                legacy_path.unlink()

        book_files = sorted(self.books_dir.glob("*.parquet"))
        trade_files = sorted(self.trades_dir.glob("*.parquet"))
        datasets["books_by_market/*.parquet"] = {
            "partitions": len(book_files),
            "bytes": sum(p.stat().st_size for p in book_files),
            "rows": stats["book_observations_total"],
        }
        datasets["trades_by_market/*.parquet"] = {
            "partitions": len(trade_files),
            "bytes": sum(p.stat().st_size for p in trade_files),
            "rows": stats["public_trades_total"],
        }

        duckdb_checks: dict[str, Any] | None = None
        if duckdb is not None:
            con = duckdb.connect(database=":memory:")
            try:
                duckdb_checks = {}
                if settled_path.exists() and stats["markets_total"] > 0:
                    duckdb_checks["settled_markets.parquet"] = int(
                        con.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(settled_path)]).fetchone()[0]
                    )
                else:
                    duckdb_checks["settled_markets.parquet"] = 0

                if candles_path.exists() and stats["minute_candles_descriptive_total"] > 0:
                    duckdb_checks["minute_candles_descriptive.parquet"] = int(
                        con.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(candles_path)]).fetchone()[0]
                    )
                else:
                    duckdb_checks["minute_candles_descriptive.parquet"] = 0

                if book_files:
                    duckdb_checks["books_by_market/*.parquet"] = sum(
                        int(pq.read_metadata(p).num_rows) for p in book_files
                    )
                else:
                    duckdb_checks["books_by_market/*.parquet"] = 0

                if trade_files:
                    duckdb_checks["trades_by_market/*.parquet"] = sum(
                        int(pq.read_metadata(p).num_rows) for p in trade_files
                    )
                else:
                    duckdb_checks["trades_by_market/*.parquet"] = 0
            finally:
                con.close()

        self.last_status = {
            "pyarrow_available": True,
            "duckdb_available": duckdb is not None,
            "last_refresh_utc": utc_iso(),
            "finalized_market_partitions": len(self._finalized_tickers),
            "datasets": datasets,
            "duckdb_verified_row_counts": duckdb_checks,
        }
        return self.last_status
