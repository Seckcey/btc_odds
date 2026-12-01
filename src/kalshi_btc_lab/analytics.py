"""Parquet export and DuckDB analytical verification over stored Kalshi KXBTC15M data."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .storage import OperationalStore
from .time_utils import utc_iso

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


class ParquetAnalytics:
    """Exports SQLite operational datasets to Parquet and runs DuckDB summary checks."""

    def __init__(self, parquet_dir: Path) -> None:
        self.parquet_dir = parquet_dir
        self.parquet_dir.mkdir(parents=True, exist_ok=True)
        self.last_status: dict[str, Any] = {
            "pyarrow_available": pa is not None,
            "duckdb_available": duckdb is not None,
            "last_refresh_utc": None,
            "datasets": {},
        }

    def export_all(self, store: OperationalStore) -> dict[str, Any]:
        """Export markets, descriptive candles, live books, and public trades to Parquet."""
        if pa is None or pq is None:
            self.last_status = {
                "pyarrow_available": False,
                "duckdb_available": duckdb is not None,
                "last_refresh_utc": utc_iso(),
                "datasets": {},
                "note": "pyarrow not installed; Parquet export skipped in this environment",
            }
            return self.last_status

        exports = {
            "settled_markets.parquet": store.iter_table_rows("markets"),
            "minute_candles_descriptive.parquet": store.iter_table_rows("minute_candles_descriptive"),
            "live_book_observations.parquet": store.iter_table_rows("book_observations"),
            "live_public_trades.parquet": store.iter_table_rows("public_trades"),
        }
        datasets: dict[str, Any] = {}
        for filename, rows in exports.items():
            dest = self.parquet_dir / filename
            if rows:
                table = pa.Table.from_pylist(rows)
                tmp_dest = dest.with_suffix(".parquet.tmp")
                pq.write_table(table, tmp_dest, compression="zstd")
                tmp_dest.replace(dest)
                datasets[filename] = {
                    "rows": len(rows),
                    "bytes": dest.stat().st_size,
                }
            else:
                datasets[filename] = {
                    "rows": 0,
                    "bytes": dest.stat().st_size if dest.exists() else 0,
                }

        duckdb_checks: dict[str, Any] | None = None
        if duckdb is not None:
            con = duckdb.connect(database=":memory:")
            try:
                duckdb_checks = {}
                for filename, meta in datasets.items():
                    path = self.parquet_dir / filename
                    if meta["rows"] > 0 and path.exists():
                        cnt = con.execute(
                            "SELECT COUNT(*) FROM read_parquet(?)",
                            [str(path)],
                        ).fetchone()[0]
                        duckdb_checks[filename] = int(cnt)
                    else:
                        duckdb_checks[filename] = 0
            finally:
                con.close()

        self.last_status = {
            "pyarrow_available": True,
            "duckdb_available": duckdb is not None,
            "last_refresh_utc": utc_iso(),
            "datasets": datasets,
            "duckdb_verified_row_counts": duckdb_checks,
        }
        return self.last_status
