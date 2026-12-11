"""Per-market & paged BRTI Parquet export with cross-process locking, explicit schemas, SHA-256 manifest, and verified pruning."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Iterator, Mapping, Sequence

from .storage import OperationalStore, _safe_segment
from .time_utils import parse_utc, utc_iso, utc_now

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

logger = logging.getLogger(__name__)

PARQUET_WRITE_BATCH_ROWS = 5_000
BRTI_EXPORT_PAGE_ROWS = 20_000
BRTI_MAX_PAGES_PER_PASS = 12
BRTI_HOT_RETENTION_HOURS = 6


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def _cross_process_export_lock(lock_path: Path) -> Iterator[None]:
    """Serialize read-merge-publish-prune across threads and CLI/collector processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        fh.seek(0)
        if lock_path.stat().st_size == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:  # pragma: no cover - POSIX container runtime
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _build_explicit_schema(rows: Sequence[dict[str, Any]], dataset_hint: str | None = None) -> Any:
    """Build a nullable Arrow schema across all rows so batch 1 nulls never cause ArrowInvalid on batch 2+."""
    assert pa is not None
    known_int_cols = {
        "id",
        "poll_sequence",
        "usable",
        "crossed_book",
        "degraded_gap_detected",
        "exchange_ts_available",
        "exchange_ts_ms",
        "is_block_trade",
        "source_ts_ms",
        "avg_60s_window_size",
        "final_15m_window_size",
        "end_period_ts",
        "executable_certifiable",
    }
    known_float_cols = {
        "latency_ms",
        "seconds_to_close",
    }

    ordered_keys: list[str] = []
    seen_keys: set[str] = set()
    first_non_null: dict[str, Any] = {}
    for row in rows:
        for k, v in row.items():
            if k not in seen_keys:
                seen_keys.add(k)
                ordered_keys.append(k)
            if v is not None and k not in first_non_null:
                first_non_null[k] = v

    fields = []
    for k in ordered_keys:
        if k in known_int_cols:
            pa_type = pa.int64()
        elif k in known_float_cols:
            pa_type = pa.float64()
        else:
            sample = first_non_null.get(k)
            if isinstance(sample, bool):
                pa_type = pa.bool_()
            elif isinstance(sample, int):
                pa_type = pa.int64()
            elif isinstance(sample, float):
                pa_type = pa.float64()
            else:
                # Default all string and all-null columns to nullable UTF-8 string
                pa_type = pa.string()
        fields.append(pa.field(k, pa_type, nullable=True))
    return pa.schema(fields)


def _write_parquet_atomic(
    dest: Path,
    rows: Sequence[dict[str, Any]],
    *,
    dataset_hint: str | None = None,
) -> tuple[int, str]:
    """Write rows to Parquet using an explicit full-dataset nullable schema and bounded Arrow batches."""
    assert pa is not None and pq is not None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_name(f"{dest.name}.tmp.{secrets.token_hex(4)}")
    try:
        if not rows:
            table = pa.Table.from_pylist([])
            pq.write_table(table, tmp_dest, compression="zstd")
        else:
            schema = _build_explicit_schema(rows, dataset_hint=dataset_hint)
            with pq.ParquetWriter(tmp_dest, schema, compression="zstd") as writer:
                for offset in range(0, len(rows), PARQUET_WRITE_BATCH_ROWS):
                    batch_tbl = pa.Table.from_pylist(
                        list(rows[offset : offset + PARQUET_WRITE_BATCH_ROWS]),
                        schema=schema,
                    )
                    writer.write_table(batch_tbl)
        tmp_dest.replace(dest)
    finally:
        if tmp_dest.exists():
            try:
                tmp_dest.unlink()
            except OSError:
                pass
    return dest.stat().st_size, _file_sha256(dest)


def _earlier_receipt_utc(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    dt_a = parse_utc(a)
    dt_b = parse_utc(b)
    if dt_a is not None and dt_b is not None:
        return a if dt_a <= dt_b else b
    return a if a <= b else b


def _stage_parquet_generation(
    dest: Path,
    new_rows: Sequence[dict[str, Any]],
    *,
    dataset_hint: str,
    key_field: str,
    merge_existing: bool,
    expected_ticker: str | None = None,
    receipt_overrides: Mapping[str, str] | None = None,
) -> tuple[Path, int, str]:
    """Stream-write or stream-merge a new Parquet generation in bounded Arrow batches without touching dest yet."""
    assert pa is not None and pq is not None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_gen = dest.with_name(f"{dest.name}.gen_tmp.{secrets.token_hex(4)}")
    total_rows = 0
    try:
        schema = _build_explicit_schema(new_rows, dataset_hint=dataset_hint)
        with pq.ParquetWriter(tmp_gen, schema, compression="zstd") as writer:
            if merge_existing and dest.exists():
                pending_new: dict[Any, dict[str, Any]] = {
                    (int(r["id"]) if key_field == "id" else str(r["trade_id"])): dict(r)
                    for r in new_rows
                }
                batches = (
                    pq.ParquetFile(dest).iter_batches(batch_size=PARQUET_WRITE_BATCH_ROWS)
                    if hasattr(pq, "ParquetFile")
                    else [pq.read_table(dest)]
                )
                for batch in batches:
                    chunk_out: list[dict[str, Any]] = []
                    for old_r in batch.to_pylist():
                        if expected_ticker is not None and str(old_r.get("ticker") or "") != expected_ticker:
                            raise ValueError(
                                f"Parquet archive row ticker mismatch in {dest}: expected {expected_ticker}, got {old_r.get('ticker')!r}"
                            )
                        rk = int(old_r["id"]) if key_field == "id" else str(old_r["trade_id"])
                        if rk in pending_new:
                            nr = pending_new.pop(rk)
                            if key_field == "trade_id":
                                prev_recv = str(old_r.get("received_at_utc") or "")
                                new_recv = str(nr.get("received_at_utc") or "")
                                earliest = _earlier_receipt_utc(prev_recv, new_recv)
                                if receipt_overrides and receipt_overrides.get(rk):
                                    earliest = _earlier_receipt_utc(earliest, receipt_overrides[rk])
                                chunk_out.append({**nr, "received_at_utc": earliest})
                            else:
                                chunk_out.append(nr)
                        else:
                            if key_field == "trade_id" and receipt_overrides and receipt_overrides.get(rk):
                                prev_recv = str(old_r.get("received_at_utc") or "")
                                earliest = _earlier_receipt_utc(prev_recv, receipt_overrides[rk])
                                chunk_out.append({**old_r, "received_at_utc": earliest})
                            else:
                                chunk_out.append(old_r)
                    if chunk_out:
                        writer.write_table(pa.Table.from_pylist(chunk_out, schema=schema))
                        total_rows += len(chunk_out)

                rem_rows = list(pending_new.values())
                if key_field == "id":
                    rem_rows.sort(key=lambda r: int(r["id"]))
                else:
                    rem_rows.sort(key=lambda r: (str(r.get("created_time") or ""), str(r["trade_id"])))
                for offset in range(0, len(rem_rows), PARQUET_WRITE_BATCH_ROWS):
                    sl = rem_rows[offset : offset + PARQUET_WRITE_BATCH_ROWS]
                    writer.write_table(pa.Table.from_pylist(sl, schema=schema))
                    total_rows += len(sl)
            else:
                ordered_new = list(new_rows)
                if key_field == "id":
                    ordered_new.sort(key=lambda r: int(r["id"]))
                else:
                    ordered_new.sort(key=lambda r: (str(r.get("created_time") or ""), str(r["trade_id"])))
                for offset in range(0, len(ordered_new), PARQUET_WRITE_BATCH_ROWS):
                    sl = ordered_new[offset : offset + PARQUET_WRITE_BATCH_ROWS]
                    writer.write_table(pa.Table.from_pylist(sl, schema=schema))
                    total_rows += len(sl)

        sha = _file_sha256(tmp_gen)
        staged = dest.with_name(f"{dest.name}.gen_committed.{sha[:16]}")
        tmp_gen.replace(staged)
        return staged, total_rows, sha
    finally:
        if tmp_gen.exists():
            try:
                tmp_gen.unlink()
            except OSError:
                pass


def promote_committed_parquet_generations(store: OperationalStore, parquet_dir: Path) -> int:
    """Promote any staged `.gen_committed.<sha16>` files matching committed SQLite manifests independently of hot rows."""
    promoted = 0
    for subdir_name in ("books_by_market", "trades_by_market"):
        sub_dir = parquet_dir / subdir_name
        if not sub_dir.exists():
            continue
        for staged in sorted(sub_dir.glob("*.parquet.gen_committed.*")):
            base_name = staged.name.split(".gen_committed.", 1)[0]
            canonical = sub_dir / base_name
            dataset_key = f"{subdir_name}/{base_name}"
            manifest = store.get_parquet_manifest(dataset_key) if hasattr(store, "get_parquet_manifest") else None
            exp_sha = str((manifest or {}).get("sha256") or "")
            try:
                if exp_sha and staged.name.endswith(f".gen_committed.{exp_sha[:16]}") and _file_sha256(staged) == exp_sha:
                    staged.replace(canonical)
                    promoted += 1
                elif exp_sha and not staged.name.endswith(f".gen_committed.{exp_sha[:16]}"):
                    staged.unlink()
            except OSError:
                pass
    return promoted


def _promote_staged_idempotent(staged: Path, canonical: Path, expected_sha: str) -> None:
    """Promote `staged -> canonical` idempotently, succeeding cleanly if another publisher already promoted `expected_sha`."""
    try:
        staged.replace(canonical)
    except FileNotFoundError:
        if not (canonical.exists() and _file_sha256(canonical) == expected_sha):
            raise


def verify_or_promote_parquet_partition(
    store: OperationalStore,
    dataset_key: str,
    path: Path,
) -> dict[str, Any] | None:
    """Ensure any committed generation for `path` is promoted, refreshing the manifest if a concurrent publisher advanced it."""
    if not hasattr(store, "get_parquet_manifest"):
        return None
    last_actual_sha = ""
    last_exp_sha = ""
    manifest: dict[str, Any] | None = None
    for _attempt in range(3):
        manifest = store.get_parquet_manifest(dataset_key)
        if manifest is None or not manifest.get("sha256"):
            return manifest
        exp_sha = str(manifest["sha256"])
        last_exp_sha = exp_sha
        staged_recovery = path.with_name(f"{path.name}.gen_committed.{exp_sha[:16]}")
        try:
            if staged_recovery.exists() and _file_sha256(staged_recovery) == exp_sha:
                staged_recovery.replace(path)
        except FileNotFoundError:
            pass
        if not path.exists():
            return manifest
        try:
            actual_sha = _file_sha256(path)
        except FileNotFoundError:
            continue
        last_actual_sha = actual_sha
        if actual_sha == exp_sha:
            return manifest
    raise RuntimeError(
        f"Parquet SHA-256 mismatch for {dataset_key}: expected {last_exp_sha}, got {last_actual_sha}"
    )


class ParquetAnalytics:
    """Exports SQLite datasets into incremental Parquet partitions, verifies manifests, and prunes safely."""

    def __init__(self, parquet_dir: Path) -> None:
        self.parquet_dir = parquet_dir
        self.books_dir = parquet_dir / "books_by_market"
        self.trades_dir = parquet_dir / "trades_by_market"
        self.brti_dir = parquet_dir / "brti_by_date"
        self.parquet_dir.mkdir(parents=True, exist_ok=True)
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.trades_dir.mkdir(parents=True, exist_ok=True)
        self.brti_dir.mkdir(parents=True, exist_ok=True)

        self._thread_lock = threading.Lock()
        self._lock_file = self.parquet_dir / ".export.lock"
        self._last_static_signatures: dict[str, tuple[int, ...]] = {}
        self._finalized_tickers: set[str] = set()
        self._backfilled_receipt_dbs: set[str] = set()
        self.last_status: dict[str, Any] = {
            "pyarrow_available": pa is not None,
            "duckdb_available": duckdb is not None,
            "last_refresh_utc": None,
            "datasets": {},
        }

    @staticmethod
    def _verify_prior_generation(
        store: OperationalStore,
        dataset_key: str,
        path: Path,
        was_pruned: bool,
        *,
        expected_ticker: str | None = None,
    ) -> bool:
        """Recover any committed generation after an interrupted rename, or refuse merge if pruned archive is corrupt."""
        manifest = store.get_parquet_manifest(dataset_key)
        if manifest is not None and manifest.get("sha256"):
            exp_sha = str(manifest["sha256"])
            staged_recovery = path.with_name(f"{path.name}.gen_committed.{exp_sha[:16]}")
            try:
                if staged_recovery.exists() and _file_sha256(staged_recovery) == exp_sha:
                    staged_recovery.replace(path)
            except FileNotFoundError:
                pass
        if not was_pruned:
            return True
        if not path.exists():
            store.record_health_event(
                session_id=None,
                severity="error",
                event_type="parquet_missing_pruned_generation",
                source="parquet_analytics",
                message=f"Previously pruned Parquet partition is missing on disk: {dataset_key}",
                details={"dataset_key": dataset_key},
            )
            return False
        if (
            dataset_key.startswith("trades_by_market/")
            and manifest is None
            and not getattr(store, "_last_receipt_backfill_complete", True)
        ):
            # Legacy unmanifested trade partition cannot be certified or overwritten while archive count gap / missing partitions persist!
            return False
        if manifest is not None and manifest.get("sha256"):
            actual_sha = _file_sha256(path)
            if actual_sha != manifest["sha256"]:
                store.record_health_event(
                    session_id=None,
                    severity="error",
                    event_type="parquet_manifest_digest_mismatch",
                    source="parquet_analytics",
                    message=f"Parquet SHA-256 mismatch against manifest for {dataset_key}",
                    details={"dataset_key": dataset_key, "expected": manifest["sha256"], "actual": actual_sha},
                )
                return False
        if expected_ticker is not None and pq is not None:
            try:
                existing_rows = pq.read_table(path).to_pylist()
            except Exception as exc:
                store.record_health_event(
                    session_id=None,
                    severity="error",
                    event_type="parquet_unreadable_pruned_generation",
                    source="parquet_analytics",
                    message=f"Previously pruned Parquet partition is unreadable: {dataset_key}: {exc}",
                    details={"dataset_key": dataset_key},
                )
                return False
            if manifest is not None and manifest.get("row_count") is not None and len(existing_rows) != int(manifest["row_count"]):
                store.record_health_event(
                    session_id=None,
                    severity="error",
                    event_type="parquet_manifest_rowcount_mismatch",
                    source="parquet_analytics",
                    message=f"Parquet row-count mismatch against manifest for {dataset_key}",
                    details={"dataset_key": dataset_key, "expected": manifest["row_count"], "actual": len(existing_rows)},
                )
                return False
            for ex_r in existing_rows:
                if str(ex_r.get("ticker") or "") != expected_ticker:
                    store.record_health_event(
                        session_id=None,
                        severity="error",
                        event_type="parquet_partition_ticker_mismatch",
                        source="parquet_analytics",
                        message=f"Parquet partition {dataset_key} contains wrong ticker {ex_r.get('ticker')!r} (expected {expected_ticker!r})",
                        details={"dataset_key": dataset_key, "expected_ticker": expected_ticker, "found_ticker": ex_r.get("ticker")},
                    )
                    return False
        return True

    def export_all(
        self,
        store: OperationalStore,
        *,
        now_override: datetime | None = None,
    ) -> dict[str, Any]:
        """Incrementally export static tables, per-market books/trades, and bounded paged BRTI part files."""
        if pa is None or pq is None:
            self.last_status = {
                "pyarrow_available": False,
                "duckdb_available": duckdb is not None,
                "last_refresh_utc": utc_iso(),
                "datasets": {},
                "note": "pyarrow not installed; Parquet export skipped in this environment",
            }
            return self.last_status

        with self._thread_lock, _cross_process_export_lock(self._lock_file):
            if hasattr(store, "attach_parquet_dir"):
                store.attach_parquet_dir(self.parquet_dir)
            promote_committed_parquet_generations(store, self.parquet_dir)
            now_dt = now_override or utc_now()
            db_key = str(getattr(store, "db_path", ""))
            if db_key not in self._backfilled_receipt_dbs and hasattr(store, "backfill_seen_trade_receipts_from_parquet"):
                try:
                    store.backfill_seen_trade_receipts_from_parquet(
                        self.parquet_dir,
                        now_override=now_dt,
                        force=False,
                    )
                except TypeError:
                    store.backfill_seen_trade_receipts_from_parquet(self.parquet_dir)
                if getattr(store, "_last_receipt_backfill_complete", True):
                    self._backfilled_receipt_dbs.add(db_key)
            stats = store.get_db_stats()
            datasets: dict[str, Any] = {}
            export_errors: list[str] = []

            # 1. Static / slowly changing tables
            settled_path = self.parquet_dir / "settled_markets.parquet"
            settled_sig = (stats["markets_total"], stats["markets_live_settled"])
            if self._last_static_signatures.get("settled_markets") != settled_sig or not settled_path.exists():
                rows = store.iter_table_rows("markets")
                if rows:
                    size, digest = _write_parquet_atomic(settled_path, rows, dataset_hint="markets")
                    store.record_parquet_manifest(dataset_key="settled_markets.parquet", row_count=len(rows), sha256=digest)
                else:
                    size = 0
                self._last_static_signatures["settled_markets"] = settled_sig
            else:
                size = settled_path.stat().st_size if settled_path.exists() else 0
            datasets["settled_markets.parquet"] = {"rows": stats["markets_total"], "bytes": size}

            candles_path = self.parquet_dir / "minute_candles_descriptive.parquet"
            candles_sig = (stats["minute_candles_descriptive_total"],)
            if self._last_static_signatures.get("candles") != candles_sig or not candles_path.exists():
                rows = store.iter_table_rows("minute_candles_descriptive")
                if rows:
                    size, digest = _write_parquet_atomic(candles_path, rows, dataset_hint="candles")
                    store.record_parquet_manifest(
                        dataset_key="minute_candles_descriptive.parquet",
                        row_count=len(rows),
                        sha256=digest,
                    )
                else:
                    size = 0
                self._last_static_signatures["candles"] = candles_sig
            else:
                size = candles_path.stat().st_size if candles_path.exists() else 0
            datasets["minute_candles_descriptive.parquet"] = {
                "rows": stats["minute_candles_descriptive_total"],
                "bytes": size,
            }

            # 2. Per-market partitioned live books and trades (only open markets or markets with hot SQLite rows!)
            closed_before = utc_iso(now_dt - timedelta(seconds=120))
            closed_tickers = set(store.get_closed_observed_tickers(closed_before))
            pruned_trade_tickers = store.get_pruned_trade_tickers()
            pruned_book_tickers = store.get_pruned_book_tickers()
            candidate_tickers = store.get_active_or_unpruned_observed_tickers(closed_before)

            for idx_cand, ticker in enumerate(candidate_tickers):
                if idx_cand > 0 and idx_cand % 10 == 0:
                    time.sleep(0.001)
                safe = _safe_segment(ticker)
                book_key = f"books_by_market/{safe}.parquet"
                trade_key = f"trades_by_market/{safe}.parquet"
                book_part = self.books_dir / f"{safe}.parquet"
                trade_part = self.trades_dir / f"{safe}.parquet"
                is_closed = ticker in closed_tickers

                try:
                    book_rows = store.iter_market_book_observations(ticker)
                    if book_rows:
                        was_b_pruned = ticker in pruned_book_tickers
                        if self._verify_prior_generation(store, book_key, book_part, was_b_pruned, expected_ticker=ticker):
                            staged_b, total_b, b_sha = _stage_parquet_generation(
                                book_part,
                                book_rows,
                                dataset_hint="books",
                                key_field="id",
                                merge_existing=(book_part.exists() and was_b_pruned),
                                expected_ticker=ticker,
                            )
                            max_book_id = max(int(r["id"]) for r in book_rows)
                            verified_b = staged_b.exists() and pq.read_metadata(staged_b).num_rows == total_b
                            if verified_b:
                                try:
                                    store.finalize_market_books_archive(
                                        ticker=ticker,
                                        dataset_key=book_key,
                                        row_count=total_b,
                                        sha256=b_sha,
                                        max_id=max_book_id,
                                        prune=is_closed,
                                    )
                                except Exception:
                                    if staged_b.exists():
                                        staged_b.unlink()
                                    raise
                                _promote_staged_idempotent(staged_b, book_part, b_sha)
                                if is_closed:
                                    pruned_book_tickers.add(ticker)
                            elif staged_b.exists():
                                staged_b.unlink()
                        else:
                            export_errors.append(f"books:{ticker}:prior_generation_verification_failed")
                    elif (
                        is_closed
                        and ticker not in pruned_book_tickers
                        and book_part.exists()
                        and store.get_parquet_manifest(book_key) is not None
                    ):
                        store.prune_exported_market_books(ticker, max_id=0)
                        pruned_book_tickers.add(ticker)
                except Exception as exc:
                    logger.exception("Parquet book export failed for %s: %s", ticker, exc)
                    export_errors.append(f"books:{ticker}:{type(exc).__name__}")

                try:
                    trade_rows = store.iter_market_public_trades(ticker)
                    if trade_rows:
                        seen_rec: dict[str, str] = {}
                        if hasattr(store, "get_first_trade_receipts_for_ticker"):
                            seen_rec = store.get_first_trade_receipts_for_ticker(ticker)
                            if seen_rec:
                                trade_rows = [
                                    {
                                        **tr,
                                        "received_at_utc": _earlier_receipt_utc(
                                            str(tr.get("received_at_utc") or ""),
                                            seen_rec.get(str(tr["trade_id"]), ""),
                                        ),
                                    }
                                    for tr in trade_rows
                                ]
                        was_t_pruned = ticker in pruned_trade_tickers
                        if self._verify_prior_generation(store, trade_key, trade_part, was_t_pruned, expected_ticker=ticker):
                            staged_t, total_t, t_sha = _stage_parquet_generation(
                                trade_part,
                                trade_rows,
                                dataset_hint="trades",
                                key_field="trade_id",
                                merge_existing=(trade_part.exists() and was_t_pruned),
                                expected_ticker=ticker,
                                receipt_overrides=seen_rec or None,
                            )
                            verified_t = staged_t.exists() and pq.read_metadata(staged_t).num_rows == total_t
                            if verified_t:
                                exported_ids = [str(r["trade_id"]) for r in trade_rows]
                                try:
                                    store.finalize_market_trades_archive(
                                        ticker=ticker,
                                        dataset_key=trade_key,
                                        row_count=total_t,
                                        sha256=t_sha,
                                        verified_trade_ids=exported_ids,
                                        prune=is_closed,
                                    )
                                except Exception:
                                    if staged_t.exists():
                                        staged_t.unlink()
                                    raise
                                _promote_staged_idempotent(staged_t, trade_part, t_sha)
                                if is_closed:
                                    pruned_trade_tickers.add(ticker)
                            elif staged_t.exists():
                                staged_t.unlink()
                        else:
                            export_errors.append(f"trades:{ticker}:prior_generation_verification_failed")
                    elif (
                        is_closed
                        and ticker not in pruned_trade_tickers
                        and trade_part.exists()
                        and store.get_parquet_manifest(trade_key) is not None
                    ):
                        store.prune_exported_market_trades(ticker, verified_trade_ids=())
                        pruned_trade_tickers.add(ticker)
                except Exception as exc:
                    logger.exception("Parquet trade export failed for %s: %s", ticker, exc)
                    export_errors.append(f"trades:{ticker}:{type(exc).__name__}")

            # 3. Bounded paged BRTI archival export (20,000 rows/page -> immutable verified part files, preserving raw_json)
            if hasattr(store, "get_parquet_manifest"):
                for orphan_cand in sorted(self.brti_dir.glob("date=*/part-*.parquet")):
                    rel_key = orphan_cand.relative_to(self.parquet_dir).as_posix()
                    if store.get_parquet_manifest(rel_key) is None:
                        try:
                            part_rows = pq.read_table(orphan_cand).to_pylist()
                        except Exception as exc:
                            quarantine = orphan_cand.with_name(f"{orphan_cand.name}.corrupt.{secrets.token_hex(3)}")
                            try:
                                orphan_cand.replace(quarantine)
                            except OSError:
                                try:
                                    orphan_cand.unlink()
                                except OSError:
                                    pass
                            store.record_health_event(
                                session_id=None,
                                severity="warning",
                                event_type="parquet_corrupt_brti_part_quarantined",
                                source="parquet_analytics",
                                message=f"Quarantined unreadable unmanifested BRTI part file {rel_key}: {type(exc).__name__}",
                                details={"dataset_key": rel_key, "error": str(exc)},
                            )
                            continue
                        try:
                            is_true_crash_orphan = False
                            if hasattr(store, "are_all_brti_rows_hot"):
                                is_true_crash_orphan = store.are_all_brti_rows_hot(part_rows)
                            elif hasattr(store, "are_all_brti_ids_hot"):
                                part_ids = [int(r["id"]) for r in part_rows if r.get("id") is not None]
                                is_true_crash_orphan = bool(part_ids) and store.are_all_brti_ids_hot(part_ids)
                            if is_true_crash_orphan:
                                # True crash orphan: every exact row is still hot in SQLite because prune never committed
                                orphan_cand.unlink()
                            else:
                                # Rows were already pruned (e.g. SQLite rebuilt/compacted without manifest): retain archive & adopt manifest!
                                if hasattr(store, "record_parquet_manifest"):
                                    store.record_parquet_manifest(
                                        dataset_key=rel_key,
                                        row_count=len(part_rows),
                                        sha256=_file_sha256(orphan_cand),
                                    )
                                store.record_health_event(
                                    session_id=None,
                                    severity="warning",
                                    event_type="parquet_unmanifested_brti_part_retained",
                                    source="parquet_analytics",
                                    message=f"Retained and adopted unmanifested archived BRTI part whose rows are no longer hot: {rel_key}",
                                    details={"dataset_key": rel_key, "rows": len(part_rows)},
                                )
                        except OSError:
                            pass
            cutoff_brti_ms = int((now_dt - timedelta(hours=BRTI_HOT_RETENTION_HOURS)).timestamp() * 1000)
            after_id = 0
            for _page_idx in range(BRTI_MAX_PAGES_PER_PASS):
                page_rows = store.iter_brti_observations_page(
                    after_id=after_id,
                    cutoff_source_ts_ms=cutoff_brti_ms,
                    limit=BRTI_EXPORT_PAGE_ROWS,
                )
                if not page_rows:
                    break
                page_min_id = int(page_rows[0]["id"])
                page_max_id = int(page_rows[-1]["id"])
                after_id = page_max_id

                by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for r in page_rows:
                    dt_str = str(r.get("received_at_utc") or "")[:10] or "unknown"
                    by_date[dt_str].append(r)

                page_manifests: list[tuple[str, int, int, str]] = []
                created_part_paths: list[Path] = []
                all_parts_ok = True
                for d_str, d_rows in sorted(by_date.items()):
                    d_safe = _safe_segment(d_str)
                    d_min_id = int(d_rows[0]["id"])
                    d_max_id = int(d_rows[-1]["id"])
                    d_rows.sort(key=lambda r: (int(r["source_ts_ms"]), int(r["id"])))
                    part_fname = f"part-{d_min_id:012d}-{d_max_id:012d}.parquet"
                    part_path = self.brti_dir / f"date={d_safe}" / part_fname
                    if part_path.exists():
                        same_content = False
                        try:
                            ex_rows = pq.read_table(part_path).to_pylist()
                            if len(ex_rows) == len(d_rows):
                                ex_keys = [
                                    (int(r["id"]), str(r.get("index_id") or ""), int(r["source_ts_ms"]), str(r.get("channel") or ""), str(r.get("value") or ""))
                                    for r in ex_rows
                                ]
                                new_keys = [
                                    (int(r["id"]), str(r.get("index_id") or ""), int(r["source_ts_ms"]), str(r.get("channel") or ""), str(r.get("value") or ""))
                                    for r in d_rows
                                ]
                                same_content = ex_keys == new_keys
                        except Exception:
                            same_content = False
                        if not same_content:
                            min_ts_ms = int(d_rows[0]["source_ts_ms"])
                            sig_src = f"{d_min_id}:{d_max_id}:{min_ts_ms}:{d_rows[-1]['source_ts_ms']}:{d_rows[0].get('value')}".encode("utf-8")
                            sig8 = hashlib.sha256(sig_src).hexdigest()[:8]
                            part_fname = f"part-{d_min_id:012d}-{d_max_id:012d}-{min_ts_ms:013d}-{sig8}.parquet"
                            part_path = self.brti_dir / f"date={d_safe}" / part_fname
                    part_rel = f"brti_by_date/date={d_safe}/{part_fname}"
                    try:
                        _, br_sha = _write_parquet_atomic(part_path, d_rows, dataset_hint="brti")
                        created_part_paths.append(part_path)
                        if part_path.exists() and pq.read_metadata(part_path).num_rows == len(d_rows):
                            page_manifests.append((part_rel, len(d_rows), d_max_id, br_sha))
                        else:
                            all_parts_ok = False
                            break
                    except Exception as exc:
                        logger.exception("Parquet BRTI part export failed (%s): %s", part_rel, exc)
                        export_errors.append(f"brti:{part_rel}:{type(exc).__name__}")
                        all_parts_ok = False
                        break

                if all_parts_ok and page_manifests:
                    try:
                        store.finalize_brti_parts_and_prune_page(
                            manifests=page_manifests,
                            min_id=page_min_id,
                            max_id=page_max_id,
                            cutoff_source_ts_ms=cutoff_brti_ms,
                        )
                    except Exception:
                        for created_p in created_part_paths:
                            try:
                                if created_p.exists():
                                    created_p.unlink()
                            except OSError:
                                pass
                        raise
                else:
                    for created_p in created_part_paths:
                        try:
                            if created_p.exists():
                                created_p.unlink()
                        except OSError:
                            pass
                    break

            for legacy_name in ("live_book_observations.parquet", "live_public_trades.parquet"):
                legacy_path = self.parquet_dir / legacy_name
                if legacy_path.exists():
                    legacy_path.unlink()

            if hasattr(store, "prune_cold_trade_receipts"):
                store.prune_cold_trade_receipts(self.parquet_dir, now_override=now_dt)

            book_files = sorted(self.books_dir.glob("*.parquet"))
            trade_files = sorted(self.trades_dir.glob("*.parquet"))
            brti_files = sorted(self.brti_dir.rglob("*.parquet"))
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
            datasets["brti_by_date/**/*.parquet"] = {
                "partitions": len(brti_files),
                "bytes": sum(p.stat().st_size for p in brti_files),
                "rows": stats["brti_observations_total"],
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

                    duckdb_checks["books_by_market/*.parquet"] = (
                        sum(int(pq.read_metadata(p).num_rows) for p in book_files) if book_files else 0
                    )
                    duckdb_checks["trades_by_market/*.parquet"] = (
                        sum(int(pq.read_metadata(p).num_rows) for p in trade_files) if trade_files else 0
                    )
                finally:
                    con.close()

            self._finalized_tickers = set(pruned_book_tickers | pruned_trade_tickers)
            finalized_count = len(self._finalized_tickers)
            self.last_status = {
                "pyarrow_available": True,
                "duckdb_available": duckdb is not None,
                "last_refresh_utc": utc_iso(),
                "finalized_market_partitions": finalized_count,
                "datasets": datasets,
                "duckdb_verified_row_counts": duckdb_checks,
                "export_errors": export_errors,
            }
            return self.last_status
