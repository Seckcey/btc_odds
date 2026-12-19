"""Append-only raw JSONL event storage and SQLite WAL operational metadata store."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterable, Iterator, Mapping, Sequence
import weakref

from .time_utils import parse_utc, utc_iso, utc_now

TRADE_RECEIPT_HOT_RETENTION_HOURS = 12
BACKFILL_STATE_KV_KEY = "trade_receipt_backfill_v1"

# In the same order as public_trades. Return a bounded history in one SQLite
# row so a CPU-bound replay thread cannot take the interpreter between each
# of the 200 rows needed by a price evaluation.
_TRADE_FIELDS = (
    "trade_id", "ticker", "created_time", "received_at_utc", "count_fp",
    "yes_price_dollars", "no_price_dollars", "taker_side", "taker_outcome_side",
    "taker_book_side", "is_block_trade", "source_mode",
)
_RECENT_TRADE_BATCH = f"""
    SELECT json_group_array(json_array({', '.join(_TRADE_FIELDS)}))
    FROM (SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time DESC LIMIT ?)
"""

STATISTICAL_COUNTERS = (
    "model_evaluations",
    "orders_submitted",
    "fills_recorded",
    "contracts_traded",
    "completed_position_episodes",
    "distinct_markets_observed",
)

LIFETIME_TOTAL_COUNTERS = (
    "book_observations_total",
    "valid_books_total",
    "public_trades_total",
    "brti_observations_total",
)


def _safe_segment(value: str | None, fallback: str = "_global") -> str:
    if not value:
        return fallback
    cleaned = "".join(ch for ch in value if ch.isalnum() or ch in ("-", "_", "."))
    return cleaned or fallback


def _stream_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


_RAW_DIR_LOCKS_GUARD = threading.Lock()
_RAW_DIR_LOCKS: dict[
    str,
    tuple[
        threading.RLock,
        list[int],
        threading.RLock,
        list[int],
        dict[Path, int],
        "weakref.WeakSet[RawEventWriter]",
    ],
] = {}


def _get_shared_raw_dir_lock(
    raw_dir: Path,
) -> tuple[
    threading.RLock,
    list[int],
    threading.RLock,
    list[int],
    dict[Path, int],
    "weakref.WeakSet[RawEventWriter]",
]:
    key = str(raw_dir.resolve())
    with _RAW_DIR_LOCKS_GUARD:
        entry = _RAW_DIR_LOCKS.get(key)
        if entry is None:
            entry = (threading.RLock(), [0], threading.RLock(), [0], {}, weakref.WeakSet())
            _RAW_DIR_LOCKS[key] = entry
        return entry


@contextmanager
def _reentrant_os_file_lock(lock_file: Path, rlock: threading.RLock, depth_box: list[int]) -> Iterator[None]:
    with rlock:
        if depth_box[0] > 0:
            depth_box[0] += 1
            try:
                yield
            finally:
                depth_box[0] -= 1
            return

        fh = lock_file.open("a+b")
        try:
            fh.seek(0)
            if lock_file.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:  # pragma: no cover
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            depth_box[0] = 1
            try:
                yield
            finally:
                depth_box[0] = 0
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


@contextmanager
def _shared_raw_compress_guard(raw_dir: Path) -> Iterator[None]:
    """Reentrant in-process + cross-process lock coordinating raw gzip & .gz.tmp.* cleanup across writers."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    rlock, depth_box, _, _, _, _ = _get_shared_raw_dir_lock(raw_dir)
    with _reentrant_os_file_lock(raw_dir / ".raw_compress.lock", rlock, depth_box):
        yield


@contextmanager
def _shared_raw_seal_guard(raw_dir: Path) -> Iterator[None]:
    """Fast (<0.05ms) reentrant in-process + cross-process OS lock serializing append(inode_check->write) with seal rename."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    _, _, seal_rlock, seal_depth_box, _, _ = _get_shared_raw_dir_lock(raw_dir)
    with _reentrant_os_file_lock(raw_dir / ".raw_seal.lock", seal_rlock, seal_depth_box):
        yield


def _sanitize_nonfinite_json(value: Any) -> Any:
    """Recursively normalize legacy NaN / Infinity tokens to None when reading historical rows."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_nonfinite_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_nonfinite_json(v) for v in value]
    return value


def is_terminal_settled_market_row(mkt: dict[str, Any] | None) -> bool:
    """Require result in ('yes','no') and terminal status ('finalized'/'settled'), allowing blank status ONLY for historical_package rows."""
    if not mkt:
        return False
    result = str(mkt.get("result") or "").strip().lower()
    if result not in ("yes", "no"):
        return False
    status = str(mkt.get("status") or "").strip().lower()
    if status in ("finalized", "settled"):
        return True
    return status == "" and mkt.get("source_kind") == "historical_package"


def normalized_terminal_market_result(mkt: dict[str, Any] | None) -> str | None:
    """Return normalized 'yes' or 'no' outcome iff `mkt` satisfies `is_terminal_settled_market_row`, else None."""
    if not is_terminal_settled_market_row(mkt) or not mkt:
        return None
    return str(mkt.get("result") or "").strip().lower()


class RawEventWriter:
    """Thread-safe append-only raw event writer with cached open handles and crash-safe gzip sealing."""

    def __init__(self, raw_dir: Path, session_id: str, max_open_handles: int = 24) -> None:
        self.raw_dir = raw_dir
        self.session_id = session_id
        self._json_session_id = json.dumps(session_id)
        self.max_open_handles = max(4, int(max_open_handles))
        (
            self._compress_lock,
            _,
            self._lock,
            _,
            self._seal_epochs,
            self._dir_writers,
        ) = _get_shared_raw_dir_lock(raw_dir)
        self._open_handles: dict[Path, Any] = {}
        self._handle_epochs: dict[Path, int] = {}
        self._batch_depth: int = 0
        self._batch_owner: int | None = None
        self._batch_verified_targets: set[Path] = set()
        self._batch_dirty_targets: set[Path] = set()
        self._orphan_recovery_done: bool = False
        self._dir_writers.add(self)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.recover_orphaned_sealing_files()

    def close(self) -> None:
        with _shared_raw_seal_guard(self.raw_dir):
            for handle in self._open_handles.values():
                try:
                    handle.flush()
                    handle.close()
                except OSError:
                    pass
            self._open_handles.clear()
            self._handle_epochs.clear()

    def _close_handle_locked(self, target: Path) -> None:
        self._batch_verified_targets.discard(target)
        self._batch_dirty_targets.discard(target)
        self._handle_epochs.pop(target, None)
        handle = self._open_handles.pop(target, None)
        if handle is not None:
            try:
                handle.flush()
                handle.close()
            except OSError:
                pass

    @contextmanager
    def batch_guard(self) -> Iterator[None]:
        """Coalesce .raw_seal.lock acquisition, inode stat checks, and flushes across a micro-batch of appends."""
        with _shared_raw_seal_guard(self.raw_dir):
            self._batch_depth += 1
            self._batch_owner = threading.get_ident()
            try:
                yield
            finally:
                self._batch_depth -= 1
                if self._batch_depth == 0:
                    self._batch_owner = None
                    dirty = list(self._batch_dirty_targets)
                    self._batch_dirty_targets.clear()
                    self._batch_verified_targets.clear()
                    for tgt in dirty:
                        h = self._open_handles.get(tgt)
                        if h is not None:
                            try:
                                h.flush()
                            except OSError:
                                pass
                            if os.name == "nt":
                                self._close_handle_locked(tgt)

    def _cached_handle_still_current_locked(self, target: Path, handle: Any) -> bool:
        if handle.closed:
            return False
        if self._handle_epochs.get(target) != self._seal_epochs.get(target, 0):
            return False
        if not target.exists():
            return False
        try:
            fd_st = os.fstat(handle.fileno())
            path_st = target.stat()
            if fd_st.st_nlink == 0:
                return False
            if fd_st.st_ino != 0 and (fd_st.st_dev, fd_st.st_ino) != (path_st.st_dev, path_st.st_ino):
                return False
        except (AttributeError, OSError, io.UnsupportedOperation):
            pass
        return True

    def _write_raw_line(self, *, stream: str, ticker: str | None, ts: str, line: str) -> str:
        date_part = ts[:10] if len(ts) >= 10 else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        market_part = _safe_segment(ticker)
        stream_part = _safe_segment(stream, "events")
        rel_path = Path(f"date={date_part}") / f"market={market_part}" / f"{stream_part}.jsonl"
        target = self.raw_dir / rel_path
        # batch_guard already holds both the process and filesystem locks.
        # Re-resolving the directory per frame yields the interpreter repeatedly
        # to CPU-heavy replay work. Only the thread holding this batch can reuse it.
        guard = nullcontext() if self._batch_owner == threading.get_ident() else _shared_raw_seal_guard(self.raw_dir)
        with guard:
            handle = self._open_handles.get(target)
            if self._batch_depth > 0 and target in self._batch_verified_targets and handle is not None and not handle.closed:
                pass
            else:
                if handle is not None and not self._cached_handle_still_current_locked(target, handle):
                    self._close_handle_locked(target)
                    handle = None
                if handle is None:
                    if len(self._open_handles) >= self.max_open_handles:
                        oldest = next(iter(self._open_handles))
                        self._close_handle_locked(oldest)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    handle = target.open("a", encoding="utf-8")
                    self._open_handles[target] = handle
                    self._handle_epochs[target] = self._seal_epochs.get(target, 0)
                if self._batch_depth > 0:
                    self._batch_verified_targets.add(target)
            handle.write(line)
            if self._batch_depth > 0:
                self._batch_dirty_targets.add(target)
            else:
                handle.flush()
                if os.name == "nt":
                    # Windows NTFS disallows cross-process os.replace while another process holds an open handle without FILE_SHARE_DELETE
                    self._close_handle_locked(target)
        return rel_path.as_posix()

    def append(
        self,
        *,
        stream: str,
        payload: dict[str, Any],
        ticker: str | None = None,
        received_at_utc: str | None = None,
        monotonic_ns_override: int | None = None,
    ) -> str:
        """Append one JSONL record using cached file descriptors; return relative path."""
        ts = received_at_utc or utc_iso()
        envelope = {
            "schema_version": 1,
            "session_id": self.session_id,
            "received_at_utc": ts,
            "monotonic_ns": int(monotonic_ns_override) if monotonic_ns_override is not None else time.monotonic_ns(),
            **payload,
        }
        line = json.dumps(envelope, separators=(",", ":"), allow_nan=False) + "\n"
        return self._write_raw_line(stream=stream, ticker=ticker, ts=ts, line=line)

    def append_raw_ws_json(
        self,
        *,
        stream: str,
        raw_json_text: str,
        parsed_fallback: dict[str, Any] | None = None,
        ticker: str | None = None,
        received_at_utc: str | None = None,
        batch_eval_boundary: bool | None = None,
        adapter_proc_seq: int | None = None,
        adapter_mono_ns: int | None = None,
        eval_completed_mono_ns: int | None = None,
        eval_gate_mono_ns: int | None = None,
        eval_outcome: str | None = None,
        eval_schema_version: int | None = None,
        eval_fee_confirmed: bool | None = None,
        eval_fee_multiplier: str | None = None,
        ticker_active: bool | None = None,
        sid_seq_rejected: bool | None = None,
        batch_post_degraded: bool | None = None,
        l2_clear_gen: int | None = None,
        l2_batch_id: int | None = None,
        brti_eval_decisions: dict[str, Any] | None = None,
        monotonic_ns_override: int | None = None,
    ) -> str:
        """Append an already-validated raw WebSocket JSON frame without re-serializing nested payloads via json.dumps."""
        ts = received_at_utc or utc_iso()
        eff_mono = int(monotonic_ns_override) if monotonic_ns_override is not None else time.monotonic_ns()
        clean_raw = raw_json_text.strip()
        if not clean_raw or "\n" in clean_raw or "\r" in clean_raw or clean_raw[0] != "{":
            obj = parsed_fallback if parsed_fallback is not None else json.loads(raw_json_text)
            payload: dict[str, Any] = {"ws_message": obj}
            if batch_eval_boundary is not None:
                payload["batch_eval_boundary"] = bool(batch_eval_boundary)
            if adapter_proc_seq is not None:
                payload["adapter_proc_seq"] = int(adapter_proc_seq)
            if adapter_mono_ns is not None:
                payload["adapter_mono_ns"] = int(adapter_mono_ns)
            if eval_gate_mono_ns is not None:
                payload["eval_gate_mono_ns"] = int(eval_gate_mono_ns)
            if eval_completed_mono_ns is not None:
                payload["eval_completed_mono_ns"] = int(eval_completed_mono_ns)
            if eval_outcome is not None:
                payload["eval_outcome"] = str(eval_outcome)
            if eval_schema_version is not None:
                payload["eval_schema_version"] = int(eval_schema_version)
            if eval_fee_confirmed is not None:
                payload["eval_fee_confirmed"] = bool(eval_fee_confirmed)
            if eval_fee_multiplier is not None:
                payload["eval_fee_multiplier"] = str(eval_fee_multiplier)
            if ticker_active is not None:
                payload["ticker_active"] = bool(ticker_active)
            if sid_seq_rejected is not None:
                payload["sid_seq_rejected"] = bool(sid_seq_rejected)
            if batch_post_degraded is not None:
                payload["batch_post_degraded"] = bool(batch_post_degraded)
            if l2_clear_gen is not None:
                payload["l2_clear_gen"] = int(l2_clear_gen)
            if l2_batch_id is not None:
                payload["l2_batch_id"] = int(l2_batch_id)
            if brti_eval_decisions is not None:
                payload["brti_eval_decisions"] = brti_eval_decisions
            return self.append(
                stream=stream,
                payload=payload,
                ticker=ticker,
                received_at_utc=ts,
                monotonic_ns_override=eff_mono,
            )
        extra_frags: list[str] = []
        if batch_eval_boundary is not None:
            extra_frags.append(f',"batch_eval_boundary":{"true" if batch_eval_boundary else "false"}')
        if adapter_proc_seq is not None:
            extra_frags.append(f',"adapter_proc_seq":{int(adapter_proc_seq)}')
        if adapter_mono_ns is not None:
            extra_frags.append(f',"adapter_mono_ns":{int(adapter_mono_ns)}')
        if eval_gate_mono_ns is not None:
            extra_frags.append(f',"eval_gate_mono_ns":{int(eval_gate_mono_ns)}')
        if eval_completed_mono_ns is not None:
            extra_frags.append(f',"eval_completed_mono_ns":{int(eval_completed_mono_ns)}')
        if eval_outcome is not None:
            extra_frags.append(f',"eval_outcome":{json.dumps(str(eval_outcome))}')
        if eval_schema_version is not None:
            extra_frags.append(f',"eval_schema_version":{int(eval_schema_version)}')
        if eval_fee_confirmed is not None:
            extra_frags.append(f',"eval_fee_confirmed":{"true" if eval_fee_confirmed else "false"}')
        if eval_fee_multiplier is not None:
            extra_frags.append(f',"eval_fee_multiplier":{json.dumps(str(eval_fee_multiplier))}')
        if ticker_active is not None:
            extra_frags.append(f',"ticker_active":{"true" if ticker_active else "false"}')
        if sid_seq_rejected is not None:
            extra_frags.append(f',"sid_seq_rejected":{"true" if sid_seq_rejected else "false"}')
        if batch_post_degraded is not None:
            extra_frags.append(f',"batch_post_degraded":{"true" if batch_post_degraded else "false"}')
        if l2_clear_gen is not None:
            extra_frags.append(f',"l2_clear_gen":{int(l2_clear_gen)}')
        if l2_batch_id is not None:
            extra_frags.append(f',"l2_batch_id":{int(l2_batch_id)}')
        if brti_eval_decisions is not None:
            extra_frags.append(f',"brti_eval_decisions":{json.dumps(brti_eval_decisions, separators=(",", ":"), allow_nan=False)}')
        line = (
            f'{{"schema_version":1,"session_id":{self._json_session_id},'
            f'"received_at_utc":{json.dumps(ts)},"monotonic_ns":{eff_mono}'
            f'{"".join(extra_frags)},"ws_message":{clean_raw}}}\n'
        )
        return self._write_raw_line(stream=stream, ticker=ticker, ts=ts, line=line)

    def _compress_sealed_pairs(
        self,
        sealed_pairs: list[tuple[Path, Path]],
        *,
        check_already_appended: bool = False,
    ) -> list[str]:
        compressed: list[str] = []
        if not sealed_pairs:
            return compressed
        with _shared_raw_compress_guard(self.raw_dir):
            for orig_jsonl, seal_path in sealed_pairs:
                if not seal_path.exists():
                    continue
                seal_bytes = seal_path.read_bytes()
                if not seal_bytes:
                    seal_path.unlink()
                    continue
                gz_path = orig_jsonl.with_name(orig_jsonl.name + ".gz")
                if check_already_appended and gz_path.exists():
                    tail_buf = bytearray()
                    keep_n = len(seal_bytes)
                    try:
                        with gzip.open(gz_path, "rb") as prev_chk:
                            while True:
                                chunk = prev_chk.read(65536)
                                if not chunk:
                                    break
                                tail_buf.extend(chunk)
                                if len(tail_buf) > keep_n * 2:
                                    del tail_buf[:-keep_n]
                        if len(tail_buf) >= keep_n and bytes(tail_buf[-keep_n:]) == seal_bytes:
                            seal_path.unlink()
                            compressed.append(gz_path.relative_to(self.raw_dir).as_posix())
                            continue
                    except OSError:
                        pass
                tmp_path = orig_jsonl.with_name(f"{orig_jsonl.name}.gz.tmp.{secrets.token_hex(4)}.tmp")
                try:
                    with gzip.open(tmp_path, "wb", compresslevel=6) as dst:
                        if gz_path.exists():
                            with gzip.open(gz_path, "rb") as prev_gz:
                                shutil.copyfileobj(prev_gz, dst)
                        dst.write(seal_bytes)
                    with gzip.open(tmp_path, "rb") as check:
                        while check.read(65536):
                            pass
                    tmp_path.replace(gz_path)
                    seal_path.unlink()
                    compressed.append(gz_path.relative_to(self.raw_dir).as_posix())
                    time.sleep(0.001)
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
        return compressed

    def recover_orphaned_sealing_files(self) -> list[str]:
        """Idempotently finish compressing any .sealing.* segments left by an interrupted process (single O(N) scandir walk)."""
        with _shared_raw_compress_guard(self.raw_dir):
            orphan_pairs: list[tuple[Path, Path]] = []
            if self.raw_dir.exists():
                try:
                    with os.scandir(self.raw_dir) as date_it:
                        date_dirs = sorted(
                            (Path(de.path) for de in date_it if de.is_dir() and de.name.startswith("date=")),
                            key=lambda p: p.name,
                        )
                    for d_dir in date_dirs:
                        with os.scandir(d_dir) as mkt_it:
                            mkt_dirs = sorted(
                                (Path(me.path) for me in mkt_it if me.is_dir() and me.name.startswith("market=")),
                                key=lambda p: p.name,
                            )
                        for m_dir in mkt_dirs:
                            with os.scandir(m_dir) as f_it:
                                for fe in f_it:
                                    fname = fe.name
                                    if ".gz.tmp." in fname:
                                        try:
                                            os.unlink(fe.path)
                                        except OSError:
                                            pass
                                    elif ".jsonl.sealing." in fname:
                                        seal_p = Path(fe.path)
                                        base_name = fname.split(".sealing.", 1)[0]
                                        orphan_pairs.append((seal_p.with_name(base_name), seal_p))
                except OSError:
                    pass
            orphan_pairs.sort(key=lambda pair: str(pair[1]))
            res = self._compress_sealed_pairs(orphan_pairs, check_already_appended=True)
            self._orphan_recovery_done = True
            return res

    def _seal_and_compress_files(self, jsonl_paths: list[Path]) -> list[str]:
        if not jsonl_paths:
            if not self._orphan_recovery_done:
                self.recover_orphaned_sealing_files()
            return []
        with _shared_raw_compress_guard(self.raw_dir):
            if not self._orphan_recovery_done:
                self.recover_orphaned_sealing_files()
            sealed_pairs: list[tuple[Path, Path]] = []
            with _shared_raw_seal_guard(self.raw_dir):
                active_writers = list(self._dir_writers)
                for jsonl_path in jsonl_paths:
                    for writer in active_writers:
                        writer._close_handle_locked(jsonl_path)
                    if not jsonl_path.exists():
                        continue
                    self._seal_epochs[jsonl_path] = self._seal_epochs.get(jsonl_path, 0) + 1
                    seal_path = jsonl_path.with_name(f"{jsonl_path.name}.sealing.{secrets.token_hex(4)}.tmp")
                    jsonl_path.replace(seal_path)
                    sealed_pairs.append((jsonl_path, seal_path))
            return self._compress_sealed_pairs(sealed_pairs)

    def compress_market_raw_files(self, ticker: str) -> list[str]:
        """Seal active .jsonl files in <0.1ms and gzip outside the append lock."""
        market_part = _safe_segment(ticker)
        candidates = sorted(self.raw_dir.glob(f"date=*/market={market_part}/*.jsonl"))
        return self._seal_and_compress_files(candidates)

    def compress_closed_market_raw_files(
        self,
        closed_tickers: Iterable[str],
        *,
        exclude_ticker: str | None = None,
    ) -> list[str]:
        """Single O(N) scandir pass across date=*/market=* to seal & compress any remaining .jsonl files for closed markets."""
        excl_safe = _safe_segment(exclude_ticker) if exclude_ticker else None
        wanted_safe = {
            s
            for t in closed_tickers
            for s in (_safe_segment(t),)
            if s and s != excl_safe
        }
        if not wanted_safe or not self.raw_dir.exists():
            if not self._orphan_recovery_done:
                self.recover_orphaned_sealing_files()
            return []
        candidates: list[Path] = []
        try:
            with os.scandir(self.raw_dir) as date_it:
                date_dirs = sorted(
                    (Path(de.path) for de in date_it if de.is_dir() and de.name.startswith("date=")),
                    key=lambda p: p.name,
                )
            for d_dir in date_dirs:
                with os.scandir(d_dir) as mkt_it:
                    for me in mkt_it:
                        if not me.is_dir() or not me.name.startswith("market="):
                            continue
                        mkt_seg = me.name[7:]
                        if mkt_seg not in wanted_safe:
                            continue
                        with os.scandir(me.path) as f_it:
                            for fe in f_it:
                                if fe.name.endswith(".jsonl") and fe.is_file():
                                    candidates.append(Path(fe.path))
        except OSError:
            pass
        candidates.sort()
        return self._seal_and_compress_files(candidates)

    def compress_prior_global_files(self, current_date_utc: str) -> list[str]:
        """Seal prior-date _global/*.jsonl files and gzip outside the append lock."""
        candidates = []
        for jsonl_path in sorted(self.raw_dir.glob("date=*/market=_global/*.jsonl")):
            date_folder = jsonl_path.parent.parent.name
            if date_folder.startswith("date=") and date_folder[5:] < current_date_utc:
                candidates.append(jsonl_path)
        return self._seal_and_compress_files(candidates)


class OperationalStore:
    """SQLite WAL store for market definitions, observations, trades, health events, and counters."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._parquet_dir: Path | None = (
            (self.db_path.parent.parent / "parquet")
            if self.db_path.parent.name == "state"
            else None
        )
        self._cold_trade_receipt_cache: OrderedDict[str, dict[str, str]] = OrderedDict()
        self._emitted_backfill_warnings: set[str] = set()
        self._last_structural_hold_fingerprint: tuple[Any, ...] | None = None
        self._last_receipt_backfill_complete: bool = True
        self._lock = threading.RLock()
        self._read_lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._read_conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._read_conn.row_factory = sqlite3.Row
        self._read_conn.execute("PRAGMA query_only=ON;")

    def close(self) -> None:
        with self._read_lock:
            self._read_conn.close()
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS collector_sessions (
                    session_id TEXT PRIMARY KEY,
                    started_at_utc TEXT NOT NULL,
                    ended_at_utc TEXT,
                    mode TEXT NOT NULL,
                    source_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    config_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS markets (
                    ticker TEXT PRIMARY KEY,
                    event_ticker TEXT,
                    title TEXT,
                    open_time TEXT,
                    close_time TEXT,
                    settlement_ts TEXT,
                    status TEXT,
                    result TEXT,
                    floor_strike_text TEXT,
                    expiration_value_text TEXT,
                    strike_type TEXT,
                    custom_strike_json TEXT,
                    price_level_structure TEXT,
                    price_ranges_json TEXT,
                    fee_multiplier TEXT,
                    rules_primary TEXT,
                    rules_secondary TEXT,
                    volume_fp TEXT,
                    open_interest_fp TEXT,
                    source_kind TEXT NOT NULL,
                    anomaly_flags_json TEXT NOT NULL,
                    first_seen_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_markets_close_time ON markets(close_time);
                CREATE INDEX IF NOT EXISTS idx_markets_source_kind ON markets(source_kind);
                CREATE INDEX IF NOT EXISTS idx_markets_result ON markets(result);

                CREATE TABLE IF NOT EXISTS minute_candles_descriptive (
                    ticker TEXT NOT NULL,
                    end_period_ts INTEGER NOT NULL,
                    end_period_utc TEXT NOT NULL,
                    yes_bid_open TEXT,
                    yes_bid_high TEXT,
                    yes_bid_low TEXT,
                    yes_bid_close TEXT,
                    yes_ask_open TEXT,
                    yes_ask_high TEXT,
                    yes_ask_low TEXT,
                    yes_ask_close TEXT,
                    price_close TEXT,
                    volume_fp TEXT,
                    open_interest_fp TEXT,
                    executable_certifiable INTEGER NOT NULL DEFAULT 0,
                    source_kind TEXT NOT NULL,
                    PRIMARY KEY (ticker, end_period_ts)
                );

                CREATE TABLE IF NOT EXISTS book_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    source_mode TEXT NOT NULL,
                    poll_sequence INTEGER,
                    requested_at_utc TEXT,
                    received_at_utc TEXT NOT NULL,
                    assembled_at_utc TEXT NOT NULL,
                    latency_ms REAL,
                    seconds_to_close REAL,
                    usable INTEGER NOT NULL,
                    crossed_book INTEGER NOT NULL,
                    degraded_gap_detected INTEGER NOT NULL,
                    exchange_ts_available INTEGER NOT NULL,
                    exchange_ts_ms INTEGER,
                    yes_bid TEXT,
                    yes_bid_size TEXT,
                    yes_ask TEXT,
                    yes_ask_size TEXT,
                    no_bid TEXT,
                    no_bid_size TEXT,
                    no_ask TEXT,
                    no_ask_size TEXT,
                    spread_yes TEXT,
                    yes_bid_depth TEXT,
                    no_bid_depth TEXT,
                    friction_yes_json TEXT,
                    friction_no_json TEXT,
                    raw_ref TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_book_obs_received ON book_observations(received_at_utc DESC);
                CREATE INDEX IF NOT EXISTS idx_book_obs_ticker_received ON book_observations(ticker, received_at_utc DESC);

                CREATE TABLE IF NOT EXISTS public_trades (
                    trade_id TEXT PRIMARY KEY,
                    ticker TEXT NOT NULL,
                    created_time TEXT NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    count_fp TEXT NOT NULL,
                    yes_price_dollars TEXT NOT NULL,
                    no_price_dollars TEXT NOT NULL,
                    taker_side TEXT,
                    taker_outcome_side TEXT,
                    taker_book_side TEXT,
                    is_block_trade INTEGER NOT NULL DEFAULT 0,
                    source_mode TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_public_trades_ticker_created ON public_trades(ticker, created_time DESC);
                CREATE INDEX IF NOT EXISTS idx_public_trades_created ON public_trades(created_time DESC);

                CREATE TABLE IF NOT EXISTS brti_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    index_id TEXT NOT NULL,
                    source_ts_ms INTEGER NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    value TEXT NOT NULL,
                    avg_60s_value TEXT,
                    avg_60s_window_size INTEGER,
                    final_15m_avg_value TEXT,
                    final_15m_window_size INTEGER,
                    channel TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    UNIQUE(index_id, source_ts_ms, channel)
                );

                CREATE TABLE IF NOT EXISTS data_health_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    created_at_utc TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    ticker TEXT,
                    message TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_health_created ON data_health_events(created_at_utc DESC);

                CREATE TABLE IF NOT EXISTS system_counters (
                    counter_name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS experiment_registry (
                    experiment_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS paper_episodes (
                    episode_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    state TEXT NOT NULL,
                    opened_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    committed_cash_usd TEXT NOT NULL,
                    realized_net_proceeds_usd TEXT NOT NULL,
                    open_quantity TEXT NOT NULL,
                    total_fees_usd TEXT NOT NULL,
                    exit_reason TEXT,
                    details_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS research_import_audit (
                    import_id TEXT PRIMARY KEY,
                    imported_at_utc TEXT NOT NULL,
                    research_dir TEXT NOT NULL,
                    manifest_verified INTEGER NOT NULL,
                    files_verified INTEGER NOT NULL,
                    summary_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    client_ip TEXT,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions(expires_at_utc);

                CREATE TABLE IF NOT EXISTS auth_login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_ip TEXT NOT NULL,
                    attempted_at_epoch INTEGER NOT NULL,
                    succeeded INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_attempts_ip_time ON auth_login_attempts(client_ip, attempted_at_epoch);

                CREATE TABLE IF NOT EXISTS paper_orders (
                    intent_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    episode_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    side_action TEXT NOT NULL,
                    requested_qty TEXT NOT NULL,
                    filled_qty TEXT NOT NULL DEFAULT '0',
                    limit_price TEXT,
                    state TEXT NOT NULL,
                    submitted_at_utc TEXT NOT NULL,
                    arrival_due_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS coordinator_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experiment_id TEXT NOT NULL,
                    coordinator_version TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    decision_utc TEXT NOT NULL,
                    action TEXT NOT NULL,
                    side TEXT,
                    skip_reason TEXT,
                    p_target REAL,
                    expected_net_return REAL,
                    details_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_coord_decisions_time ON coordinator_decisions(id DESC);

                CREATE TABLE IF NOT EXISTS observed_markets (
                    ticker TEXT PRIMARY KEY,
                    first_seen_utc TEXT NOT NULL,
                    trades_exported_and_pruned INTEGER NOT NULL DEFAULT 0,
                    books_exported_and_pruned INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS parquet_export_manifest (
                    dataset_key TEXT PRIMARY KEY,
                    row_count INTEGER NOT NULL,
                    max_row_id INTEGER,
                    sha256 TEXT NOT NULL,
                    exported_at_utc TEXT NOT NULL,
                    pruned_at_utc TEXT
                );

                CREATE TABLE IF NOT EXISTS seen_trade_receipts (
                    trade_id TEXT PRIMARY KEY,
                    ticker TEXT NOT NULL,
                    first_received_at_utc TEXT NOT NULL,
                    is_override INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_seen_trades_tkr ON seen_trade_receipts(ticker);

                CREATE TABLE IF NOT EXISTS system_kv_state (
                    state_key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS experiment_safety_latches (
                    experiment_id TEXT PRIMARY KEY,
                    latched INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    latched_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS experiment_cohort_starts (
                    cohort_key TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    cohort_spec_hash TEXT NOT NULL,
                    forward_start_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_brti_obs_source_ts ON brti_observations(source_ts_ms DESC);
                CREATE INDEX IF NOT EXISTS idx_brti_obs_received_at_id ON brti_observations(received_at_utc ASC, id ASC);
                CREATE INDEX IF NOT EXISTS idx_paper_ep_exp_tkr ON paper_episodes(experiment_id, ticker);
                """
            )
            obs_cols = {
                str(r["name"])
                for r in cur.execute("PRAGMA table_info(observed_markets)").fetchall()
            }
            if "books_exported_and_pruned" not in obs_cols:
                cur.execute(
                    "ALTER TABLE observed_markets ADD COLUMN books_exported_and_pruned INTEGER NOT NULL DEFAULT 0"
                )
            seen_cols = {
                str(r["name"])
                for r in cur.execute("PRAGMA table_info(seen_trade_receipts)").fetchall()
            }
            if "is_override" not in seen_cols:
                cur.execute(
                    "ALTER TABLE seen_trade_receipts ADD COLUMN is_override INTEGER NOT NULL DEFAULT 0"
                )
            now = utc_iso()
            for name in STATISTICAL_COUNTERS:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc)
                    VALUES (?, 0, ?)
                    """,
                    (name, now),
                )
            existing_counters = {
                r["counter_name"]: int(r["value"])
                for r in cur.execute("SELECT counter_name, value FROM system_counters").fetchall()
            }
            if "contracts_traded_hundredths" not in existing_counters:
                base_ct = existing_counters.get("contracts_traded", 0)
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('contracts_traded_hundredths', ?, ?)",
                    (int(base_ct) * 100, now),
                )
            seen_tr_cnt = cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0]
            if seen_tr_cnt == 0:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc)
                    SELECT trade_id, ticker, received_at_utc FROM public_trades
                    """
                )
            if "book_observations_total" not in existing_counters:
                b_tot = cur.execute("SELECT COUNT(*) FROM book_observations").fetchone()[0]
                v_tot = cur.execute("SELECT COUNT(*) FROM book_observations WHERE usable = 1").fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('book_observations_total', ?, ?)",
                    (int(b_tot), now),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('valid_books_total', ?, ?)",
                    (int(v_tot), now),
                )
            if "public_trades_total" not in existing_counters:
                t_tot = cur.execute("SELECT COUNT(*) FROM public_trades").fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('public_trades_total', ?, ?)",
                    (int(t_tot), now),
                )
            if "brti_observations_total" not in existing_counters:
                br_tot = cur.execute("SELECT COUNT(*) FROM brti_observations").fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('brti_observations_total', ?, ?)",
                    (int(br_tot), now),
                )
            obs_mkt_count = cur.execute("SELECT COUNT(*) FROM observed_markets").fetchone()[0]
            if obs_mkt_count == 0:
                cur.execute(
                    "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) "
                    "SELECT ticker, MIN(received_at_utc) FROM book_observations GROUP BY ticker"
                )
                cur.execute(
                    "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) "
                    "SELECT DISTINCT ticker, ? FROM public_trades",
                    (now,),
                )
                c_obs = cur.execute("SELECT COUNT(*) FROM observed_markets").fetchone()[0]
                cur.execute(
                    "UPDATE system_counters SET value = ?, updated_at_utc = ? WHERE counter_name = 'distinct_markets_observed'",
                    (int(c_obs), now),
                )
            cur.execute(
                """
                INSERT OR IGNORE INTO experiment_registry
                    (experiment_id, name, phase, status, created_at_utc, config_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "exp_000_public_collection_and_friction_audit",
                    "Phase A Public REST Collector & +3% Friction Baseline",
                    "Phase A",
                    "active_observation",
                    now,
                    json.dumps(
                        {
                            "series": "KXBTC15M",
                            "execution_mode": "paper_readonly",
                            "target_net_roi": "0.03",
                            "audit_contracts": "100",
                            "external_feeds_enabled": False,
                        }
                    ),
                    "Baseline public collection, historical audit import, and live depth/fee friction mapping. No orders placed.",
                ),
            )
            self._conn.commit()

    def start_session(self, session_id: str, mode: str, source_mode: str, config_dict: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO collector_sessions
                    (session_id, started_at_utc, mode, source_mode, status, config_json)
                VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (session_id, utc_iso(), mode, source_mode, json.dumps(config_dict)),
            )
            self._conn.commit()

    def end_session(self, session_id: str, status: str = "stopped") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE collector_sessions
                SET ended_at_utc = ?, status = ?
                WHERE session_id = ?
                """,
                (utc_iso(), status, session_id),
            )
            self._conn.commit()

    def upsert_markets(self, rows: Iterable[dict[str, Any]]) -> int:
        now = utc_iso()
        count = 0
        with self._lock:
            cur = self._conn.cursor()
            for row in rows:
                cur.execute(
                    """
                    INSERT INTO markets (
                        ticker, event_ticker, title, open_time, close_time, settlement_ts,
                        status, result, floor_strike_text, expiration_value_text, strike_type,
                        custom_strike_json, price_level_structure, price_ranges_json,
                        fee_multiplier, rules_primary, rules_secondary, volume_fp,
                        open_interest_fp, source_kind, anomaly_flags_json, first_seen_utc,
                        updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        event_ticker = COALESCE(excluded.event_ticker, markets.event_ticker),
                        title = COALESCE(excluded.title, markets.title),
                        open_time = COALESCE(excluded.open_time, markets.open_time),
                        close_time = COALESCE(excluded.close_time, markets.close_time),
                        settlement_ts = COALESCE(excluded.settlement_ts, markets.settlement_ts),
                        status = COALESCE(excluded.status, markets.status),
                        result = CASE
                            WHEN excluded.result IN ('yes', 'no') THEN excluded.result
                            ELSE markets.result
                        END,
                        floor_strike_text = COALESCE(excluded.floor_strike_text, markets.floor_strike_text),
                        expiration_value_text = CASE
                            WHEN excluded.expiration_value_text IS NOT NULL AND excluded.expiration_value_text != ''
                                THEN excluded.expiration_value_text
                            ELSE markets.expiration_value_text
                        END,
                        strike_type = COALESCE(excluded.strike_type, markets.strike_type),
                        custom_strike_json = COALESCE(excluded.custom_strike_json, markets.custom_strike_json),
                        price_level_structure = COALESCE(excluded.price_level_structure, markets.price_level_structure),
                        price_ranges_json = COALESCE(excluded.price_ranges_json, markets.price_ranges_json),
                        fee_multiplier = COALESCE(excluded.fee_multiplier, markets.fee_multiplier),
                        rules_primary = COALESCE(excluded.rules_primary, markets.rules_primary),
                        rules_secondary = COALESCE(excluded.rules_secondary, markets.rules_secondary),
                        volume_fp = COALESCE(excluded.volume_fp, markets.volume_fp),
                        open_interest_fp = COALESCE(excluded.open_interest_fp, markets.open_interest_fp),
                        source_kind = CASE
                            WHEN markets.source_kind = 'live_collector' OR excluded.source_kind = 'live_collector'
                                THEN 'live_collector'
                            ELSE excluded.source_kind
                        END,
                        anomaly_flags_json = excluded.anomaly_flags_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        row["ticker"],
                        row.get("event_ticker"),
                        row.get("title"),
                        row.get("open_time"),
                        row.get("close_time"),
                        row.get("settlement_ts"),
                        row.get("status"),
                        row.get("result"),
                        row.get("floor_strike_text"),
                        row.get("expiration_value_text"),
                        row.get("strike_type"),
                        row.get("custom_strike_json"),
                        row.get("price_level_structure"),
                        row.get("price_ranges_json"),
                        row.get("fee_multiplier", "1"),
                        row.get("rules_primary"),
                        row.get("rules_secondary"),
                        row.get("volume_fp"),
                        row.get("open_interest_fp"),
                        row.get("source_kind", "live_collector"),
                        row.get("anomaly_flags_json", "[]"),
                        row.get("first_seen_utc", now),
                        now,
                    ),
                )
                count += 1
            self._conn.commit()
        return count

    def _record_observed_market(self, cur: sqlite3.Cursor, ticker: str, seen_utc: str) -> None:
        cur.execute(
            "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) VALUES (?, ?)",
            (ticker, seen_utc),
        )
        if cur.rowcount > 0:
            cur.execute(
                "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'distinct_markets_observed'",
                (seen_utc,),
            )

    def insert_minute_candles(self, rows: Iterable[dict[str, Any]]) -> int:
        count = 0
        with self._lock:
            cur = self._conn.cursor()
            for row in rows:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO minute_candles_descriptive (
                        ticker, end_period_ts, end_period_utc,
                        yes_bid_open, yes_bid_high, yes_bid_low, yes_bid_close,
                        yes_ask_open, yes_ask_high, yes_ask_low, yes_ask_close,
                        price_close, volume_fp, open_interest_fp,
                        executable_certifiable, source_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        row["ticker"],
                        row["end_period_ts"],
                        row["end_period_utc"],
                        row.get("yes_bid_open"),
                        row.get("yes_bid_high"),
                        row.get("yes_bid_low"),
                        row.get("yes_bid_close"),
                        row.get("yes_ask_open"),
                        row.get("yes_ask_high"),
                        row.get("yes_ask_low"),
                        row.get("yes_ask_close"),
                        row.get("price_close"),
                        row.get("volume_fp"),
                        row.get("open_interest_fp"),
                        row.get("source_kind", "historical_package"),
                    ),
                )
                count += cur.rowcount
            self._conn.commit()
        return count

    def insert_book_observation(self, obs: dict[str, Any]) -> int:
        now = utc_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO book_observations (
                    session_id, ticker, source_mode, poll_sequence,
                    requested_at_utc, received_at_utc, assembled_at_utc, latency_ms, seconds_to_close,
                    usable, crossed_book, degraded_gap_detected, exchange_ts_available, exchange_ts_ms,
                    yes_bid, yes_bid_size, yes_ask, yes_ask_size,
                    no_bid, no_bid_size, no_ask, no_ask_size,
                    spread_yes, yes_bid_depth, no_bid_depth,
                    friction_yes_json, friction_no_json, raw_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    obs["session_id"],
                    obs["ticker"],
                    obs["source_mode"],
                    obs.get("poll_sequence"),
                    obs.get("requested_at_utc"),
                    obs["received_at_utc"],
                    obs["assembled_at_utc"],
                    obs.get("latency_ms"),
                    obs.get("seconds_to_close"),
                    int(bool(obs["usable"])),
                    int(bool(obs["crossed_book"])),
                    int(bool(obs["degraded_gap_detected"])),
                    int(bool(obs["exchange_ts_available"])),
                    obs.get("exchange_ts_ms"),
                    obs.get("yes_bid"),
                    obs.get("yes_bid_size"),
                    obs.get("yes_ask"),
                    obs.get("yes_ask_size"),
                    obs.get("no_bid"),
                    obs.get("no_bid_size"),
                    obs.get("no_ask"),
                    obs.get("no_ask_size"),
                    obs.get("spread_yes"),
                    obs.get("yes_bid_depth"),
                    obs.get("no_bid_depth"),
                    json.dumps(obs.get("friction_yes")) if obs.get("friction_yes") is not None else None,
                    json.dumps(obs.get("friction_no")) if obs.get("friction_no") is not None else None,
                    obs.get("raw_ref"),
                ),
            )
            obs_id = cur.lastrowid
            self._record_observed_market(cur, obs["ticker"], now)
            cur.execute(
                "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'book_observations_total'",
                (now,),
            )
            if obs["usable"]:
                cur.execute(
                    "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'valid_books_total'",
                    (now,),
                )
            self._conn.commit()
            return int(obs_id)

    def attach_parquet_dir(self, parquet_dir: Path) -> None:
        self._parquet_dir = parquet_dir

    @staticmethod
    def _earlier_utc_pair(a: str, b: str) -> tuple[str, bool]:
        """Return (earliest_timestamp_str, second_arg_b_was_strictly_earlier_than_a)."""
        if not a:
            return (b, bool(b))
        if not b:
            return (a, False)
        dt_a = parse_utc(a)
        dt_b = parse_utc(b)
        if dt_a is not None and dt_b is not None:
            if dt_b < dt_a:
                return (b, True)
            return (a, False)
        if b < a:
            return (b, True)
        return (a, False)

    @staticmethod
    def _sync_persisted_backfill_receipt_count_cur(cur: sqlite3.Cursor, now_utc: str) -> None:
        kv_row = cur.execute(
            "SELECT value_json FROM system_kv_state WHERE state_key = ?",
            (BACKFILL_STATE_KV_KEY,),
        ).fetchone()
        if kv_row is None:
            return
        try:
            payload = json.loads(str(kv_row[0]))
        except Exception:
            return
        if not payload.get("complete"):
            return
        cnt = int(cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0])
        payload["hot_receipts_count"] = cnt
        cur.execute(
            "UPDATE system_kv_state SET value_json = ?, updated_at_utc = ? WHERE state_key = ?",
            (json.dumps(payload, separators=(",", ":")), now_utc, BACKFILL_STATE_KV_KEY),
        )

    def _lookup_cold_archived_trade_receipt(self, ticker: str, trade_id: str) -> tuple[bool, str]:
        """Check single-market archived Parquet partition on demand for cold pruned tickers (>12h old)."""
        p_dir = self._parquet_dir
        if p_dir is None:
            return (False, "")
        cached = self._cold_trade_receipt_cache.get(ticker)
        if cached is not None:
            self._cold_trade_receipt_cache.move_to_end(ticker)
            return (trade_id in cached, cached.get(trade_id, ""))
        safe_tkr = _safe_segment(ticker)
        d_key = f"trades_by_market/{safe_tkr}.parquet"
        part_file = p_dir / "trades_by_market" / f"{safe_tkr}.parquet"
        if not part_file.exists():
            return (False, "")
        try:
            import pyarrow.parquet as pq

            m_info = self.get_parquet_manifest(d_key)
            if m_info is not None and m_info.get("sha256"):
                actual_sha = _stream_file_sha256(part_file)
                if actual_sha != str(m_info["sha256"]):
                    return (False, "")
            if hasattr(pq, "ParquetFile"):
                pf = pq.ParquetFile(part_file)
                avail_cols = set(pf.schema_arrow.names) if hasattr(pf, "schema_arrow") else {"trade_id", "ticker", "received_at_utc"}
                want_cols = [c for c in ("trade_id", "ticker", "received_at_utc", "created_time") if c in avail_cols]
                batches = pf.iter_batches(batch_size=4096, columns=want_cols or None)
            else:
                batches = [pq.read_table(part_file)]
            all_rows: list[dict[str, Any]] = []
            for b in batches:
                all_rows.extend(b.to_pylist())
            if m_info is not None and m_info.get("row_count") is not None and len(all_rows) != int(m_info["row_count"]):
                return (False, "")
            t_map: dict[str, str] = {}
            for r in all_rows:
                if str(r.get("ticker") or "") != ticker:
                    return (False, "")
                rtid = r.get("trade_id")
                if rtid:
                    t_map[str(rtid)] = str(r.get("received_at_utc") or r.get("created_time") or "")
            self._cold_trade_receipt_cache[ticker] = t_map
            while len(self._cold_trade_receipt_cache) > 8:
                self._cold_trade_receipt_cache.popitem(last=False)
            return (trade_id in t_map, t_map.get(trade_id, ""))
        except Exception:
            return (False, "")

    def insert_public_trades(self, trades: Iterable[dict[str, Any]], source_mode: str = "rest_trades") -> int:
        received = utc_iso()
        inserted = 0
        brand_new_total = 0
        receipts_mutated = False
        tickers_in_batch: set[str] = set()
        pruned_cache: dict[str, bool] = {}
        with self._lock:
            cur = self._conn.cursor()
            for trade in trades:
                tid = str(trade["trade_id"])
                tkr = str(trade["ticker"])
                tickers_in_batch.add(tkr)
                cand_recv = str(trade.get("received_at_utc") or received)
                if tkr not in pruned_cache:
                    om = cur.execute(
                        "SELECT trades_exported_and_pruned FROM observed_markets WHERE ticker = ?",
                        (tkr,),
                    ).fetchone()
                    pruned_cache[tkr] = bool(om and om[0])
                seen_row = cur.execute(
                    "SELECT first_received_at_utc FROM seen_trade_receipts WHERE trade_id = ?",
                    (tid,),
                ).fetchone()
                if seen_row is not None:
                    prev_recv = str(seen_row[0])
                    eff_recv, cand_is_earlier = self._earlier_utc_pair(prev_recv, cand_recv)
                    if cand_is_earlier:
                        cur.execute(
                            "UPDATE seen_trade_receipts SET first_received_at_utc = ?, is_override = CASE WHEN ? THEN 1 ELSE is_override END WHERE trade_id = ?",
                            (eff_recv, 1 if pruned_cache[tkr] else 0, tid),
                        )
                        if not pruned_cache[tkr]:
                            cur.execute(
                                "UPDATE public_trades SET received_at_utc = ? WHERE trade_id = ? AND ticker = ?",
                                (eff_recv, tid, tkr),
                            )
                    if pruned_cache[tkr]:
                        # Already archived to Parquet and pruned from SQLite; skip hot re-insertion
                        continue
                else:
                    if pruned_cache[tkr]:
                        in_cold_arch, cold_recv = self._lookup_cold_archived_trade_receipt(tkr, tid)
                        if in_cold_arch:
                            eff_recv, cand_is_earlier = self._earlier_utc_pair(cold_recv, cand_recv)
                            if cand_is_earlier:
                                cur.execute(
                                    "INSERT OR REPLACE INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override) VALUES (?, ?, ?, 1)",
                                    (tid, tkr, eff_recv),
                                )
                                receipts_mutated = True
                            continue
                    hot_existing = cur.execute(
                        "SELECT received_at_utc FROM public_trades WHERE trade_id = ?",
                        (tid,),
                    ).fetchone()
                    if hot_existing is not None:
                        eff_recv, cand_is_earlier = self._earlier_utc_pair(str(hot_existing[0]), cand_recv)
                        cur.execute(
                            "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override) VALUES (?, ?, ?, 0)",
                            (tid, tkr, eff_recv),
                        )
                        receipts_mutated = True
                        if cand_is_earlier:
                            cur.execute(
                                "UPDATE public_trades SET received_at_utc = ? WHERE trade_id = ? AND ticker = ?",
                                (eff_recv, tid, tkr),
                            )
                    else:
                        brand_new_total += 1
                        eff_recv = cand_recv
                        cur.execute(
                            "INSERT INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override) VALUES (?, ?, ?, 0)",
                            (tid, tkr, eff_recv),
                        )
                        receipts_mutated = True

                cur.execute(
                    """
                    INSERT OR IGNORE INTO public_trades (
                        trade_id, ticker, created_time, received_at_utc,
                        count_fp, yes_price_dollars, no_price_dollars,
                        taker_side, taker_outcome_side, taker_book_side,
                        is_block_trade, source_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        tkr,
                        trade["created_time"],
                        eff_recv,
                        str(trade["count_fp"]),
                        str(trade["yes_price_dollars"]),
                        str(trade["no_price_dollars"]),
                        trade.get("taker_side"),
                        trade.get("taker_outcome_side"),
                        trade.get("taker_book_side"),
                        int(bool(trade.get("is_block_trade", False))),
                        source_mode,
                    ),
                )
                inserted += cur.rowcount
            for tkr in tickers_in_batch:
                self._record_observed_market(cur, tkr, received)
            if brand_new_total > 0:
                cur.execute(
                    "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'public_trades_total'",
                    (brand_new_total, received),
                )
            if receipts_mutated:
                self._sync_persisted_backfill_receipt_count_cur(cur, received)
            self._conn.commit()
        return inserted

    def insert_brti_observation(self, obs: dict[str, Any]) -> bool:
        src_ms = obs.get("source_ts_ms")
        if src_ms is None or int(src_ms) <= 0:
            return False
        recv = obs.get("received_at_utc", utc_iso())
        raw_payload = obs.get("raw_json")
        if not isinstance(raw_payload, str) or not raw_payload:
            raw_payload = json.dumps(
                {k: v for k, v in obs.items() if k != "raw_json"},
                separators=(",", ":"),
            )
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT OR IGNORE INTO brti_observations (
                    index_id, source_ts_ms, received_at_utc, value,
                    avg_60s_value, avg_60s_window_size,
                    final_15m_avg_value, final_15m_window_size,
                    channel, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    obs["index_id"],
                    int(src_ms),
                    recv,
                    obs["value"],
                    obs.get("avg_60s_value"),
                    obs.get("avg_60s_window_size"),
                    obs.get("final_15m_avg_value"),
                    obs.get("final_15m_window_size"),
                    obs["channel"],
                    raw_payload,
                ),
            )
            inserted = cur.rowcount > 0
            if inserted:
                cur.execute(
                    "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'brti_observations_total'",
                    (recv,),
                )
            self._conn.commit()
            return inserted

    def get_recent_brti_observations(self, limit: int = 2400) -> list[dict[str, Any]]:
        with self._read_lock:
            rows = self._read_conn.execute(
                """
                SELECT index_id, source_ts_ms, received_at_utc, value,
                       avg_60s_value, avg_60s_window_size,
                       final_15m_avg_value, final_15m_window_size, channel, raw_json
                FROM brti_observations
                ORDER BY source_ts_ms DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out = [dict(r) for r in rows]
            out.reverse()
            return out

    def get_latest_brti_observation(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT index_id, source_ts_ms, received_at_utc, value,
                       avg_60s_value, avg_60s_window_size,
                       final_15m_avg_value, final_15m_window_size, channel, raw_json
                FROM brti_observations
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row is not None else None

    def record_health_event(
        self,
        *,
        session_id: str | None,
        severity: str,
        event_type: str,
        source: str,
        message: str,
        ticker: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        det_payload = dict(details) if isinstance(details, dict) else {}
        det_payload.setdefault("_recorded_monotonic_ns", time.monotonic_ns())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO data_health_events (
                    session_id, created_at_utc, severity, event_type, source, ticker, message, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    utc_iso(),
                    severity,
                    event_type,
                    source,
                    ticker,
                    message,
                    json.dumps(det_payload),
                ),
            )
            self._conn.commit()

    def record_import_audit(
        self,
        *,
        import_id: str,
        research_dir: str,
        manifest_verified: bool,
        files_verified: int,
        summary: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO research_import_audit
                    (import_id, imported_at_utc, research_dir, manifest_verified, files_verified, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    utc_iso(),
                    research_dir,
                    int(manifest_verified),
                    files_verified,
                    json.dumps(summary),
                ),
            )
            self._conn.commit()

    def get_latest_import_audit(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM research_import_audit ORDER BY imported_at_utc DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return {
                "import_id": row["import_id"],
                "imported_at_utc": row["imported_at_utc"],
                "research_dir": row["research_dir"],
                "manifest_verified": bool(row["manifest_verified"]),
                "files_verified": row["files_verified"],
                "summary": json.loads(row["summary_json"]),
            }

    def get_counters(self) -> dict[str, int]:
        names = (*STATISTICAL_COUNTERS, "contracts_traded_hundredths")
        placeholders = ",".join("?" for _ in names)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT counter_name, value FROM system_counters WHERE counter_name IN ({placeholders})",
                names,
            ).fetchall()
            out = {row["counter_name"]: int(row["value"]) for row in rows}
            hundredths = out.pop("contracts_traded_hundredths", out.get("contracts_traded", 0) * 100)
            out["contracts_traded"] = max(out.get("contracts_traded", 0), hundredths // 100)
            return out

    def ping(self) -> bool:
        """Fast O(1) liveness check without full-table scans."""
        with self._lock:
            self._conn.execute("SELECT 1").fetchone()
            return True

    def get_recent_book_observations(self, limit: int = 25, ticker: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM book_observations WHERE ticker = ? ORDER BY id DESC LIMIT ?",
                    (ticker, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM book_observations ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["friction_yes"] = json.loads(item.pop("friction_yes_json")) if item.get("friction_yes_json") else None
                item["friction_no"] = json.loads(item.pop("friction_no_json")) if item.get("friction_no_json") else None
                out.append(item)
            return out

    def get_recent_trades(self, ticker: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            if ticker and 0 < limit <= 200:
                try:
                    packed = self._conn.execute(_RECENT_TRADE_BATCH, (ticker, limit)).fetchone()[0]
                except sqlite3.OperationalError as exc:
                    # Older SQLite builds can omit JSON support.
                    if "no such function: json_" not in str(exc):
                        raise
                else:
                    return [dict(zip(_TRADE_FIELDS, row, strict=True)) for row in json.loads(packed)]
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time DESC LIMIT ?",
                    (ticker, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM public_trades ORDER BY created_time DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_health_events(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM data_health_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(item)
            return out

    def get_market(self, ticker: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM markets WHERE ticker = ?", (ticker,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["price_ranges"] = json.loads(item["price_ranges_json"]) if item.get("price_ranges_json") else None
            item["anomaly_flags"] = json.loads(item["anomaly_flags_json"]) if item.get("anomaly_flags_json") else []
            return item

    def get_recent_settled_markets(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ticker, open_time, close_time, settlement_ts, result,
                       floor_strike_text, expiration_value_text, volume_fp, source_kind, anomaly_flags_json
                FROM markets
                WHERE LOWER(TRIM(COALESCE(result, ''))) IN ('yes', 'no')
                  AND (
                      LOWER(TRIM(COALESCE(status, ''))) IN ('settled', 'finalized')
                      OR (TRIM(COALESCE(status, '')) = '' AND source_kind = 'historical_package')
                  )
                ORDER BY close_time DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_db_stats(self) -> dict[str, Any]:
        with self._read_lock:
            c = self._read_conn
            markets_total = c.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
            markets_hist = c.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'historical_package'"
            ).fetchone()[0]
            markets_live = c.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'live_collector'"
            ).fetchone()[0]
            markets_live_settled = c.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'live_collector' AND LOWER(TRIM(COALESCE(result, ''))) IN ('yes', 'no') AND LOWER(TRIM(COALESCE(status, ''))) IN ('settled', 'finalized')"
            ).fetchone()[0]
            candles_total = c.execute("SELECT COUNT(*) FROM minute_candles_descriptive").fetchone()[0]
            lifetime_rows = {
                r["counter_name"]: int(r["value"])
                for r in c.execute(
                    "SELECT counter_name, value FROM system_counters WHERE counter_name IN ('book_observations_total', 'valid_books_total', 'public_trades_total', 'brti_observations_total')"
                ).fetchall()
            }
            books_total = lifetime_rows.get("book_observations_total", 0)
            valid_books_total = lifetime_rows.get("valid_books_total", 0)
            trades_total = lifetime_rows.get("public_trades_total", 0)
            brti_hot = int(c.execute("SELECT COUNT(*) FROM brti_observations").fetchone()[0])
            brti_total = max(brti_hot, lifetime_rows.get("brti_observations_total", 0))
            health_errors = c.execute(
                "SELECT COUNT(*) FROM data_health_events WHERE severity IN ('error', 'warning')"
            ).fetchone()[0]
            sessions_total = c.execute("SELECT COUNT(*) FROM collector_sessions").fetchone()[0]
            experiments = [
                dict(r)
                for r in c.execute(
                    "SELECT experiment_id, name, phase, status, created_at_utc FROM experiment_registry ORDER BY created_at_utc"
                ).fetchall()
            ]
            lat_rows = c.execute(
                "SELECT latency_ms FROM book_observations WHERE latency_ms IS NOT NULL ORDER BY id DESC LIMIT 200"
            ).fetchall()
            latencies = sorted(float(r[0]) for r in lat_rows)
            median_lat = latencies[len(latencies) // 2] if latencies else None
            max_lat = max(latencies) if latencies else None
            return {
                "markets_total": int(markets_total),
                "markets_historical_package": int(markets_hist),
                "markets_live_collector": int(markets_live),
                "markets_live_settled": int(markets_live_settled),
                "minute_candles_descriptive_total": int(candles_total),
                "book_observations_total": int(books_total),
                "valid_books_total": int(valid_books_total),
                "public_trades_total": int(trades_total),
                "brti_observations_total": int(brti_total),
                "health_warnings_and_errors_total": int(health_errors),
                "collector_sessions_total": int(sessions_total),
                "recent_200_book_latency_ms_median": round(median_lat, 2) if median_lat is not None else None,
                "recent_200_book_latency_ms_max": round(max_lat, 2) if max_lat is not None else None,
                "experiments": experiments,
            }

    def get_observed_market_tickers(self) -> list[str]:
        """Return distinct tickers present in live book_observations or public_trades (O(1) table scan)."""
        with self._lock:
            rows = self._conn.execute("SELECT ticker FROM observed_markets ORDER BY ticker").fetchall()
            return [str(r[0]) for r in rows]

    def get_closed_observed_tickers(self, closed_before_utc: str) -> list[str]:
        """Return observed tickers whose close_time <= closed_before_utc."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.ticker
                FROM observed_markets o
                JOIN markets m ON m.ticker = o.ticker
                WHERE m.close_time IS NOT NULL
                  AND m.close_time <= ?
                ORDER BY m.close_time
                """,
                (closed_before_utc,),
            ).fetchall()
            return [str(r[0]) for r in rows]

    def get_pruned_trade_tickers(self) -> set[str]:
        """Return observed tickers whose trades are already verified in Parquet and pruned from SQLite."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT ticker FROM observed_markets WHERE trades_exported_and_pruned = 1"
            ).fetchall()
            return {str(r[0]) for r in rows}

    def get_pruned_book_tickers(self) -> set[str]:
        """Return observed tickers whose book_observations are already verified in Parquet and pruned."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT ticker FROM observed_markets WHERE books_exported_and_pruned = 1"
            ).fetchall()
            return {str(r[0]) for r in rows}

    def get_active_or_unpruned_observed_tickers(self, closed_before_utc: str | None = None) -> list[str]:
        """Return observed tickers whose market is still open or that have any remaining hot rows in SQLite."""
        cutoff = closed_before_utc or "1970-01-01T00:00:00Z"
        with self._read_lock:
            rows = self._read_conn.execute(
                """
                SELECT o.ticker
                FROM observed_markets o
                LEFT JOIN markets m ON m.ticker = o.ticker
                WHERE m.close_time IS NULL OR m.close_time >= ?
                UNION
                SELECT DISTINCT ticker FROM book_observations
                UNION
                SELECT DISTINCT ticker FROM public_trades
                ORDER BY ticker
                """,
                (cutoff,),
            ).fetchall()
            return [str(r[0]) for r in rows]

    def prune_cold_trade_receipts(
        self,
        parquet_dir: Path,
        *,
        now_override: datetime | None = None,
    ) -> int:
        """Drop non-override SQLite receipt rows for manifested, pruned markets closed longer than the hot redelivery horizon."""
        self._parquet_dir = parquet_dir
        ref_now = now_override or utc_now()
        cutoff_dt = ref_now - timedelta(hours=TRADE_RECEIPT_HOT_RETENTION_HOURS)
        with self._read_lock:
            cand_rows = self._read_conn.execute(
                """
                SELECT DISTINCT s.ticker, m.close_time
                FROM seen_trade_receipts s
                JOIN observed_markets o ON o.ticker = s.ticker
                JOIN markets m ON m.ticker = s.ticker
                WHERE s.is_override = 0
                  AND o.trades_exported_and_pruned = 1
                  AND m.close_time IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM public_trades p WHERE p.ticker = s.ticker)
                """
            ).fetchall()
            manifests = {
                str(r[0])
                for r in self._read_conn.execute(
                    "SELECT dataset_key FROM parquet_export_manifest WHERE dataset_key LIKE 'trades_by_market/%.parquet'"
                ).fetchall()
            }
        eligible_tickers: list[str] = []
        for r in cand_rows:
            tkr = str(r[0])
            c_dt = parse_utc(r[1])
            if c_dt is None or c_dt >= cutoff_dt:
                continue
            d_key = f"trades_by_market/{_safe_segment(tkr)}.parquet"
            if d_key in manifests and (parquet_dir / d_key).exists():
                eligible_tickers.append(tkr)
        if not eligible_tickers:
            return 0
        deleted_total = 0
        with self._lock:
            cur = self._conn.cursor()
            now_s = utc_iso(ref_now)
            try:
                for offset in range(0, len(eligible_tickers), 400):
                    chunk = eligible_tickers[offset : offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    cur.execute(
                        f"DELETE FROM seen_trade_receipts WHERE is_override = 0 AND ticker IN ({placeholders})",
                        tuple(chunk),
                    )
                    deleted_total += max(0, cur.rowcount)
                if deleted_total > 0:
                    self._sync_persisted_backfill_receipt_count_cur(cur, now_s)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return deleted_total

    def backfill_seen_trade_receipts_from_parquet(
        self,
        parquet_dir: Path,
        *,
        now_override: datetime | None = None,
        force: bool = True,
    ) -> int:
        """Backfill hot seen_trade_receipts from verified trade Parquet partitions with persistent completion & structural-hold gating."""
        self._parquet_dir = parquet_dir
        ref_now = now_override or utc_now()
        cold_cutoff_dt = ref_now - timedelta(hours=TRADE_RECEIPT_HOT_RETENTION_HOURS)
        with self._read_lock:
            manifest_by_key = {
                str(r["dataset_key"]): dict(r)
                for r in self._read_conn.execute(
                    "SELECT dataset_key, row_count, sha256 FROM parquet_export_manifest WHERE dataset_key LIKE 'trades_by_market/%.parquet'"
                ).fetchall()
            }
            pruned_tickers = [
                str(r[0])
                for r in self._read_conn.execute(
                    "SELECT ticker FROM observed_markets WHERE trades_exported_and_pruned = 1"
                ).fetchall()
            ]
            market_close_by_tkr = {
                str(r[0]): str(r[1])
                for r in self._read_conn.execute(
                    "SELECT ticker, close_time FROM markets WHERE close_time IS NOT NULL"
                ).fetchall()
            }
            hot_tickers_set = {
                str(r[0])
                for r in self._read_conn.execute("SELECT DISTINCT ticker FROM public_trades").fetchall()
            }
            hot_trades_count = int(self._read_conn.execute("SELECT COUNT(*) FROM public_trades").fetchone()[0])
            seen_count = int(self._read_conn.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0])
            cur_tot_r0 = self._read_conn.execute(
                "SELECT value FROM system_counters WHERE counter_name = 'public_trades_total'"
            ).fetchone()
            current_total_0 = int(cur_tot_r0[0]) if cur_tot_r0 is not None else 0
            kv_row = self._read_conn.execute(
                "SELECT value_json FROM system_kv_state WHERE state_key = ?",
                (BACKFILL_STATE_KV_KEY,),
            ).fetchone()
        persisted_kv: dict[str, Any] = {}
        if kv_row is not None:
            try:
                persisted_kv = json.loads(str(kv_row[0]))
            except Exception:
                persisted_kv = {}

        pruned_set = set(pruned_tickers)
        expected_keys: set[str] = {
            k for k, m in manifest_by_key.items() if int(m.get("row_count") or 0) > 0
        }
        legacy_pruned_without_manifest_keys: set[str] = set()
        for tkr in pruned_tickers:
            d_key = f"trades_by_market/{_safe_segment(tkr)}.parquet"
            m_entry = manifest_by_key.get(d_key)
            if m_entry is None:
                expected_keys.add(d_key)
                legacy_pruned_without_manifest_keys.add(d_key)
            elif int(m_entry.get("row_count") or 0) > 0:
                expected_keys.add(d_key)

        trades_dir = parquet_dir / "trades_by_market"
        if not trades_dir.exists():
            self._last_receipt_backfill_complete = len(expected_keys) == 0
            return 0
        try:
            import pyarrow.parquet as pq
        except ImportError:
            self._last_receipt_backfill_complete = False
            return 0

        # Promote any committed `.gen_committed.<sha16>` trade partitions before verifying files on disk
        for d_key, m_info in manifest_by_key.items():
            exp_sha = str(m_info.get("sha256") or "")
            if not exp_sha:
                continue
            canonical = parquet_dir / d_key
            staged = canonical.with_name(f"{canonical.name}.gen_committed.{exp_sha[:16]}")
            try:
                if staged.exists() and _stream_file_sha256(staged) == exp_sha:
                    staged.replace(canonical)
            except OSError:
                pass

        if not force:
            if (
                persisted_kv.get("complete") is True
                and int(persisted_kv.get("hot_receipts_count", -1)) == seen_count
                and len(legacy_pruned_without_manifest_keys) == 0
                and all((parquet_dir / k).exists() for k in expected_keys)
            ):
                self._last_receipt_backfill_complete = True
                return 0

            dir_sig_pre = tuple(
                (p.name, st.st_size, st.st_mtime_ns)
                for p in sorted(trades_dir.glob("*.parquet"))
                for st in (p.stat(),)
            )
            cur_hold_fp = (
                dir_sig_pre,
                len(expected_keys),
                len(legacy_pruned_without_manifest_keys),
                hot_trades_count,
                current_total_0,
            )
            if (
                self._last_structural_hold_fingerprint is not None
                and cur_hold_fp == self._last_structural_hold_fingerprint
            ):
                self._last_receipt_backfill_complete = False
                return 0

        def _earlier_utc_str(a: str, b: str) -> tuple[str, bool]:
            """Return (earliest_timestamp_str, existing_a_was_strictly_later_than_b)."""
            if not a:
                return (b, False)
            if not b:
                return (a, False)
            dt_a = parse_utc(a)
            dt_b = parse_utc(b)
            if dt_a is not None and dt_b is not None:
                if dt_a > dt_b:
                    return b, True
                return a, False
            if a > b:
                return b, True
            return a, False

        inserted_total = 0
        io_read_errors = 0
        missing_expected_keys = sorted(k for k in expected_keys if not (parquet_dir / k).exists())
        # Clear warning suppression for any previously missing key that has now been restored on disk
        for prev_w in list(self._emitted_backfill_warnings):
            if prev_w.startswith("miss:") and prev_w[5:] not in missing_expected_keys:
                self._emitted_backfill_warnings.discard(prev_w)
        failed_files = len(missing_expected_keys)
        emitted_this_pass = 0
        for miss_key in missing_expected_keys:
            w_tag = f"miss:{miss_key}"
            if w_tag in self._emitted_backfill_warnings:
                continue
            self._emitted_backfill_warnings.add(w_tag)
            if emitted_this_pass < 5:
                self.record_health_event(
                    session_id=None,
                    severity="warning",
                    event_type="parquet_missing_trade_partition",
                    source="parquet_backfill",
                    message=f"Expected archived trade partition missing during receipt backfill: {miss_key}",
                    details={"dataset_key": miss_key},
                )
                emitted_this_pass += 1

        ticker_by_safe_stem: dict[str, str] = {}
        for known_tkr in pruned_set | set(market_close_by_tkr) | hot_tickers_set:
            ticker_by_safe_stem[_safe_segment(known_tkr)] = known_tkr

        cold_unique_total = 0
        seen_cold_tickers: set[str] = set()
        verified_legacy_manifests: list[tuple[str, int, str]] = []
        for idx_pf, part_file in enumerate(sorted(trades_dir.glob("*.parquet"))):
            if idx_pf > 0 and idx_pf % 25 == 0:
                time.sleep(0.001)
            d_key = f"trades_by_market/{part_file.name}"
            m_info = manifest_by_key.get(d_key)
            if m_info is None and d_key not in legacy_pruned_without_manifest_keys:
                # Ignore stray unmanifested files so an unverified file never alters receipts, hot rows, or counters!
                continue
            try:
                actual_sha = _stream_file_sha256(part_file)
                if m_info is not None and m_info.get("sha256") and actual_sha != str(m_info["sha256"]):
                    failed_files += 1
                    continue

                cand_tkr = ticker_by_safe_stem.get(part_file.stem)
                cand_close_dt = parse_utc(market_close_by_tkr.get(cand_tkr)) if cand_tkr else None
                cand_looks_cold = bool(
                    cand_tkr
                    and cand_tkr not in seen_cold_tickers
                    and cand_tkr in pruned_set
                    and cand_tkr not in hot_tickers_set
                    and cand_close_dt is not None
                    and cand_close_dt < cold_cutoff_dt
                )

                if cand_looks_cold:
                    if hasattr(pq, "ParquetFile"):
                        pf = pq.ParquetFile(part_file)
                        avail_cols = set(pf.schema_arrow.names) if hasattr(pf, "schema_arrow") else {"trade_id", "ticker"}
                        want_cols = [c for c in ("trade_id", "ticker") if c in avail_cols]
                        batches = pf.iter_batches(batch_size=4096, columns=want_cols or None)
                    else:
                        batches = [pq.read_table(part_file)]
                    row_count_total = 0
                    ticker_mismatch = False
                    cold_part_tkr: str | None = None
                    part_tids: set[str] = set()
                    for batch in batches:
                        b_rows = batch.to_pylist()
                        row_count_total += len(b_rows)
                        for r in b_rows:
                            rtid = r.get("trade_id")
                            if not rtid:
                                continue
                            row_tkr = str(r.get("ticker") or "")
                            if not row_tkr or _safe_segment(row_tkr) != part_file.stem:
                                ticker_mismatch = True
                                break
                            if cold_part_tkr is None:
                                cold_part_tkr = row_tkr
                            elif row_tkr != cold_part_tkr:
                                ticker_mismatch = True
                                break
                            part_tids.add(str(rtid))
                        del b_rows
                        if ticker_mismatch:
                            break
                    if m_info is not None and m_info.get("row_count") is not None and row_count_total != int(m_info["row_count"]):
                        part_tids.clear()
                        failed_files += 1
                        continue
                    if ticker_mismatch:
                        part_tids.clear()
                        failed_files += 1
                        continue
                    actual_tkr = cold_part_tkr or cand_tkr or ""
                    actual_close_dt = parse_utc(market_close_by_tkr.get(actual_tkr)) if actual_tkr else None
                    with self._read_lock:
                        has_hot_pub_now = bool(
                            actual_tkr
                            and self._read_conn.execute(
                                "SELECT 1 FROM public_trades WHERE ticker = ? LIMIT 1",
                                (actual_tkr,),
                            ).fetchone()
                        )
                        hot_seen_for_tkr = (
                            {
                                str(r[0])
                                for r in self._read_conn.execute(
                                    "SELECT trade_id FROM seen_trade_receipts WHERE ticker = ?",
                                    (actual_tkr,),
                                ).fetchall()
                            }
                            if actual_tkr and not has_hot_pub_now
                            else set()
                        )
                    actual_is_cold = bool(
                        actual_tkr
                        and actual_tkr not in seen_cold_tickers
                        and actual_tkr in pruned_set
                        and not has_hot_pub_now
                        and actual_close_dt is not None
                        and actual_close_dt < cold_cutoff_dt
                    )
                    if actual_is_cold:
                        if d_key in legacy_pruned_without_manifest_keys:
                            verified_legacy_manifests.append((d_key, row_count_total, actual_sha))
                        if part_tids:
                            seen_cold_tickers.add(actual_tkr)
                            cold_unique_total += len(part_tids - hot_seen_for_tkr)
                        part_tids.clear()
                        hot_seen_for_tkr.clear()
                        continue
                    part_tids.clear()
                    hot_seen_for_tkr.clear()

                if hasattr(pq, "ParquetFile"):
                    pf = pq.ParquetFile(part_file)
                    avail_cols = set(pf.schema_arrow.names) if hasattr(pf, "schema_arrow") else {"trade_id", "ticker", "received_at_utc"}
                    want_cols = [c for c in ("trade_id", "ticker", "received_at_utc", "created_time") if c in avail_cols]
                    batches = pf.iter_batches(batch_size=4096, columns=want_cols or None)
                else:
                    batches = [pq.read_table(part_file)]
                row_count_total = 0
                ticker_mismatch = False
                params: list[tuple[str, str, str]] = []
                for batch in batches:
                    b_rows = batch.to_pylist()
                    row_count_total += len(b_rows)
                    for r in b_rows:
                        if not r.get("trade_id"):
                            continue
                        row_tkr = str(r.get("ticker") or "")
                        if not row_tkr or _safe_segment(row_tkr) != part_file.stem:
                            ticker_mismatch = True
                            break
                        params.append(
                            (
                                str(r["trade_id"]),
                                row_tkr,
                                str(r.get("received_at_utc") or r.get("created_time") or ""),
                            )
                        )
                    del b_rows
                    if ticker_mismatch:
                        break
                if m_info is not None and m_info.get("row_count") is not None and row_count_total != int(m_info["row_count"]):
                    params.clear()
                    failed_files += 1
                    continue
                if ticker_mismatch:
                    params.clear()
                    failed_files += 1
                    continue
                if d_key in legacy_pruned_without_manifest_keys:
                    verified_legacy_manifests.append((d_key, row_count_total, actual_sha))
                if not params:
                    continue

                with self._lock:
                    try:
                        cur = self._conn.cursor()
                        now_utc = utc_iso(ref_now)
                        reconciled_redeliveries = 0
                        part_tickers = {tkr for _, tkr, _ in params}
                        pruned_map: dict[str, bool] = {}
                        has_hot_pub_map: dict[str, bool] = {}
                        existing_by_tid: dict[str, str] = {}
                        for pt in part_tickers:
                            om = cur.execute(
                                "SELECT trades_exported_and_pruned FROM observed_markets WHERE ticker = ?",
                                (pt,),
                            ).fetchone()
                            pruned_map[pt] = bool(om and om[0])
                            has_hot_pub_map[pt] = bool(
                                cur.execute("SELECT 1 FROM public_trades WHERE ticker = ? LIMIT 1", (pt,)).fetchone()
                            )
                            for er in cur.execute(
                                "SELECT trade_id, first_received_at_utc FROM seen_trade_receipts WHERE ticker = ?",
                                (pt,),
                            ).fetchall():
                                existing_by_tid[str(er[0])] = str(er[1])

                        to_insert: list[tuple[str, str, str]] = []
                        overlap_rows: list[tuple[str, str, str, str]] = []
                        for tid, tkr, arch_recv in params:
                            prev_recv = existing_by_tid.get(tid)
                            if prev_recv is None:
                                to_insert.append((tid, tkr, arch_recv))
                                existing_by_tid[tid] = arch_recv
                            else:
                                overlap_rows.append((tid, tkr, arch_recv, prev_recv))

                        if to_insert:
                            before_changes = self._conn.total_changes
                            cur.executemany(
                                "INSERT OR IGNORE INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override) VALUES (?, ?, ?, 0)",
                                to_insert,
                            )
                            actually_inserted = max(0, self._conn.total_changes - before_changes)
                            inserted_total += actually_inserted
                            if actually_inserted < len(to_insert):
                                for tid, tkr, arch_recv in to_insert:
                                    cross = cur.execute(
                                        "SELECT ticker, first_received_at_utc FROM seen_trade_receipts WHERE trade_id = ?",
                                        (tid,),
                                    ).fetchone()
                                    if cross is not None and str(cross[0]) != tkr:
                                        overlap_rows.append((tid, tkr, arch_recv, str(cross[1])))

                        for tid, tkr, arch_recv, prev_recv in overlap_rows:
                            if prev_recv == arch_recv and not has_hot_pub_map[tkr]:
                                continue
                            earliest_recv, existing_was_later = _earlier_utc_str(prev_recv, arch_recv)
                            if earliest_recv and earliest_recv != prev_recv:
                                cur.execute(
                                    "UPDATE seen_trade_receipts SET first_received_at_utc = ? WHERE trade_id = ?",
                                    (earliest_recv, tid),
                                )
                            if pruned_map[tkr]:
                                deleted_hot_dup = False
                                if has_hot_pub_map[tkr]:
                                    cur.execute(
                                        "DELETE FROM public_trades WHERE trade_id = ? AND ticker = ?",
                                        (tid, tkr),
                                    )
                                    deleted_hot_dup = cur.rowcount > 0
                                if deleted_hot_dup or existing_was_later:
                                    reconciled_redeliveries += 1
                            elif existing_was_later and earliest_recv:
                                cur.execute(
                                    "UPDATE public_trades SET received_at_utc = ? WHERE trade_id = ? AND ticker = ?",
                                    (earliest_recv, tid, tkr),
                                )
                                reconciled_redeliveries += 1
                        if reconciled_redeliveries > 0:
                            cur.execute(
                                "UPDATE system_counters SET value = MAX(0, value - ?), updated_at_utc = ? WHERE counter_name = 'public_trades_total'",
                                (reconciled_redeliveries, now_utc),
                            )
                        self._conn.commit()
                    except Exception:
                        self._conn.rollback()
                        raise
                    finally:
                        params.clear()
            except Exception:
                failed_files += 1
                io_read_errors += 1
                continue

        gap_event_payload: dict[str, Any] | None = None
        if failed_files == 0:
            with self._lock:
                try:
                    cur = self._conn.cursor()
                    now_utc = utc_iso(ref_now)
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO seen_trade_receipts (trade_id, ticker, first_received_at_utc, is_override)
                        SELECT trade_id, ticker, received_at_utc, 0 FROM public_trades
                        """
                    )
                    hot_seen_count = int(cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0])
                    exact_unique = cold_unique_total + hot_seen_count
                    cur_tot_row = cur.execute(
                        "SELECT value FROM system_counters WHERE counter_name = 'public_trades_total'"
                    ).fetchone()
                    current_total = int(cur_tot_row[0]) if cur_tot_row is not None else 0
                    if legacy_pruned_without_manifest_keys and exact_unique < current_total:
                        # Unmanifested legacy partition(s) + hot rows account for fewer unique trades than historical counter: preserve counter & hold incomplete!
                        failed_files += 1
                        gap_tag = f"gap:{exact_unique}:{current_total}"
                        if gap_tag not in self._emitted_backfill_warnings:
                            self._emitted_backfill_warnings.add(gap_tag)
                            gap_event_payload = {
                                "archive_plus_hot_unique": exact_unique,
                                "public_trades_total": current_total,
                                "legacy_unmanifested_partitions": len(legacy_pruned_without_manifest_keys),
                            }
                    else:
                        if not legacy_pruned_without_manifest_keys or exact_unique > current_total:
                            cur.execute(
                                "UPDATE system_counters SET value = ?, updated_at_utc = ? WHERE counter_name = 'public_trades_total'",
                                (exact_unique, now_utc),
                            )
                        for leg_key, leg_rows, leg_sha in verified_legacy_manifests:
                            self._upsert_manifest_cur(
                                cur,
                                dataset_key=leg_key,
                                row_count=leg_rows,
                                sha256=leg_sha,
                                max_row_id=None,
                                pruned=True,
                                now_utc=now_utc,
                            )
                        final_hot_cnt = int(cur.execute("SELECT COUNT(*) FROM seen_trade_receipts").fetchone()[0])
                        cur.execute(
                            """
                            INSERT INTO system_kv_state (state_key, value_json, updated_at_utc)
                            VALUES (?, ?, ?)
                            ON CONFLICT(state_key) DO UPDATE SET
                                value_json = excluded.value_json,
                                updated_at_utc = excluded.updated_at_utc
                            """,
                            (
                                BACKFILL_STATE_KV_KEY,
                                json.dumps({"complete": True, "hot_receipts_count": final_hot_cnt}, separators=(",", ":")),
                                now_utc,
                            ),
                        )
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise

        if gap_event_payload is not None:
            self.record_health_event(
                session_id=None,
                severity="warning",
                event_type="parquet_trade_archive_count_gap",
                source="parquet_backfill",
                message=(
                    f"Trade archive + hot rows ({gap_event_payload['archive_plus_hot_unique']}) "
                    f"below historical public_trades_total ({gap_event_payload['public_trades_total']}); "
                    "preserving lifetime counter and holding legacy backfill open"
                ),
                details=gap_event_payload,
            )

        if failed_files == 0:
            self._last_structural_hold_fingerprint = None
            self.prune_cold_trade_receipts(parquet_dir, now_override=ref_now)
        else:
            with self._lock:
                try:
                    self._conn.execute(
                        """
                        INSERT INTO system_kv_state (state_key, value_json, updated_at_utc)
                        VALUES (?, '{"complete":false}', ?)
                        ON CONFLICT(state_key) DO UPDATE SET
                            value_json = '{"complete":false}',
                            updated_at_utc = excluded.updated_at_utc
                        """,
                        (BACKFILL_STATE_KV_KEY, utc_iso(ref_now)),
                    )
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
            if io_read_errors == 0:
                dir_sig_post = tuple(
                    (p.name, st.st_size, st.st_mtime_ns)
                    for p in sorted(trades_dir.glob("*.parquet"))
                    for st in (p.stat(),)
                )
                with self._read_lock:
                    ht_after = int(self._read_conn.execute("SELECT COUNT(*) FROM public_trades").fetchone()[0])
                    ct_r = self._read_conn.execute(
                        "SELECT value FROM system_counters WHERE counter_name = 'public_trades_total'"
                    ).fetchone()
                    ct_after = int(ct_r[0]) if ct_r is not None else 0
                self._last_structural_hold_fingerprint = (
                    dir_sig_post,
                    len(expected_keys),
                    len(legacy_pruned_without_manifest_keys),
                    ht_after,
                    ct_after,
                )
            else:
                self._last_structural_hold_fingerprint = None

        self._last_receipt_backfill_complete = failed_files == 0
        return inserted_total

    def get_first_trade_receipts_for_ticker(self, ticker: str) -> dict[str, str]:
        """Return durable earliest receipt timestamps by trade_id for `ticker`."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT trade_id, first_received_at_utc FROM seen_trade_receipts WHERE ticker = ?",
                (ticker,),
            ).fetchall()
            return {str(r[0]): str(r[1]) for r in rows}

    def are_all_brti_rows_hot(self, rows: Sequence[Mapping[str, Any]]) -> bool:
        """Return True iff `rows` is non-empty and every archived BRTI row identically matches a hot row in `brti_observations`."""
        if not rows:
            return False
        wanted: list[tuple[int, str, int, str, str]] = []
        for r in rows:
            if r.get("id") is None or r.get("source_ts_ms") is None:
                return False
            wanted.append(
                (
                    int(r["id"]),
                    str(r.get("index_id") or ""),
                    int(r["source_ts_ms"]),
                    str(r.get("channel") or ""),
                    str(r.get("value") or ""),
                )
            )
        unique_ids = sorted({w[0] for w in wanted})
        with self._read_lock:
            hot_by_id: dict[int, tuple[str, int, str, str]] = {}
            for offset in range(0, len(unique_ids), 800):
                chunk = unique_ids[offset : offset + 800]
                placeholders = ",".join("?" for _ in chunk)
                fetched = self._read_conn.execute(
                    f"SELECT id, index_id, source_ts_ms, channel, value FROM brti_observations WHERE id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for fr in fetched:
                    hot_by_id[int(fr[0])] = (str(fr[1]), int(fr[2]), str(fr[3]), str(fr[4]))
        for rid, idx_id, ts_ms, chan, val in wanted:
            if hot_by_id.get(rid) != (idx_id, ts_ms, chan, val):
                return False
        return True

    def are_all_brti_ids_hot(self, ids: Sequence[int]) -> bool:
        """Return True iff `ids` is non-empty and every integer id is currently hot in `brti_observations`."""
        unique_ids = sorted({int(x) for x in ids})
        if not unique_ids:
            return False
        with self._read_lock:
            found = 0
            for offset in range(0, len(unique_ids), 800):
                chunk = unique_ids[offset : offset + 800]
                placeholders = ",".join("?" for _ in chunk)
                cnt = self._read_conn.execute(
                    f"SELECT COUNT(*) FROM brti_observations WHERE id IN ({placeholders})",
                    tuple(chunk),
                ).fetchone()[0]
                found += int(cnt)
            return found == len(unique_ids)

    def get_safety_latch(self, experiment_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT experiment_id, latched, reason, latched_at_utc FROM experiment_safety_latches WHERE experiment_id = ? AND latched = 1",
                (experiment_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def set_safety_latch(self, experiment_id: str, reason: str) -> None:
        now = utc_iso()
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO experiment_safety_latches (experiment_id, latched, reason, latched_at_utc)
                    VALUES (?, 1, ?, ?)
                    ON CONFLICT(experiment_id) DO UPDATE SET
                        latched = 1,
                        reason = excluded.reason,
                        latched_at_utc = COALESCE(experiment_safety_latches.latched_at_utc, excluded.latched_at_utc)
                    """,
                    (experiment_id, str(reason), now),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_or_init_cohort_forward_start(
        self,
        experiment_id: str,
        cohort_spec_hash: str,
        default_start_utc: str | None = None,
    ) -> str:
        cohort_key = f"{experiment_id}:{cohort_spec_hash}"
        start_val = default_start_utc or "1970-01-01T00:00:00Z"
        with self._lock:
            row = self._conn.execute(
                "SELECT forward_start_utc FROM experiment_cohort_starts WHERE cohort_key = ?",
                (cohort_key,),
            ).fetchone()
            if row is not None:
                return str(row["forward_start_utc"])
            try:
                self._conn.execute(
                    """
                    INSERT INTO experiment_cohort_starts (cohort_key, experiment_id, cohort_spec_hash, forward_start_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cohort_key, experiment_id, cohort_spec_hash, start_val),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return start_val

    def get_parquet_manifest(self, dataset_key: str) -> dict[str, Any] | None:
        with self._read_lock:
            row = self._read_conn.execute(
                "SELECT * FROM parquet_export_manifest WHERE dataset_key = ?",
                (dataset_key,),
            ).fetchone()
            return dict(row) if row is not None else None

    def record_parquet_manifest(
        self,
        *,
        dataset_key: str,
        row_count: int,
        sha256: str,
        max_row_id: int | None = None,
        pruned: bool = False,
    ) -> None:
        now = utc_iso()
        with self._lock:
            self._upsert_manifest_cur(
                self._conn.cursor(),
                dataset_key=dataset_key,
                row_count=row_count,
                sha256=sha256,
                max_row_id=max_row_id,
                pruned=pruned,
                now_utc=now,
            )
            self._conn.commit()

    @staticmethod
    def _upsert_manifest_cur(
        cur: sqlite3.Cursor,
        *,
        dataset_key: str,
        row_count: int,
        sha256: str,
        max_row_id: int | None,
        pruned: bool,
        now_utc: str,
    ) -> None:
        cur.execute(
            """
            INSERT INTO parquet_export_manifest
                (dataset_key, row_count, max_row_id, sha256, exported_at_utc, pruned_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(dataset_key) DO UPDATE SET
                row_count = excluded.row_count,
                max_row_id = COALESCE(excluded.max_row_id, parquet_export_manifest.max_row_id),
                sha256 = excluded.sha256,
                exported_at_utc = excluded.exported_at_utc,
                pruned_at_utc = COALESCE(excluded.pruned_at_utc, parquet_export_manifest.pruned_at_utc)
            """,
            (dataset_key, int(row_count), max_row_id, sha256, now_utc, now_utc if pruned else None),
        )

    def finalize_market_trades_archive(
        self,
        *,
        ticker: str,
        dataset_key: str,
        row_count: int,
        sha256: str,
        verified_trade_ids: Sequence[str],
        prune: bool,
    ) -> int:
        """Atomically record the trade Parquet manifest and prune verified trade_ids when closed (rolls back on error)."""
        now = utc_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                deleted = 0
                if prune:
                    ids = list(verified_trade_ids)
                    for i in range(0, len(ids), 450):
                        chunk = ids[i : i + 450]
                        placeholders = ",".join("?" for _ in chunk)
                        cur.execute(
                            f"DELETE FROM public_trades WHERE ticker = ? AND trade_id IN ({placeholders})",
                            [ticker, *chunk],
                        )
                        deleted += cur.rowcount
                    cur.execute(
                        "UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?",
                        (ticker,),
                    )
                self._upsert_manifest_cur(
                    cur,
                    dataset_key=dataset_key,
                    row_count=row_count,
                    sha256=sha256,
                    max_row_id=None,
                    pruned=prune,
                    now_utc=now,
                )
                cur.execute(
                    "UPDATE seen_trade_receipts SET is_override = 0 WHERE ticker = ? AND is_override = 1",
                    (ticker,),
                )
                self._conn.commit()
                self._cold_trade_receipt_cache.pop(ticker, None)
                return int(deleted)
            except Exception:
                self._conn.rollback()
                raise

    def finalize_market_books_archive(
        self,
        *,
        ticker: str,
        dataset_key: str,
        row_count: int,
        sha256: str,
        max_id: int,
        prune: bool,
    ) -> int:
        """Atomically record the book Parquet manifest and prune verified book_observations up to max_id (rolls back on error)."""
        now = utc_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                deleted = 0
                if prune:
                    cur.execute("DELETE FROM book_observations WHERE ticker = ? AND id <= ?", (ticker, int(max_id)))
                    deleted = cur.rowcount
                    cur.execute(
                        "UPDATE observed_markets SET books_exported_and_pruned = 1 WHERE ticker = ?",
                        (ticker,),
                    )
                self._upsert_manifest_cur(
                    cur,
                    dataset_key=dataset_key,
                    row_count=row_count,
                    sha256=sha256,
                    max_row_id=int(max_id),
                    pruned=prune,
                    now_utc=now,
                )
                self._conn.commit()
                return int(deleted)
            except Exception:
                self._conn.rollback()
                raise

    def prune_exported_market_trades(self, ticker: str, verified_trade_ids: Sequence[str] | None = None) -> int:
        """Delete only verified exported trade_ids for a closed market, rolling back on error."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                deleted = 0
                if verified_trade_ids is None:
                    cur.execute("DELETE FROM public_trades WHERE ticker = ?", (ticker,))
                    deleted = cur.rowcount
                else:
                    ids = list(verified_trade_ids)
                    for i in range(0, len(ids), 450):
                        chunk = ids[i : i + 450]
                        placeholders = ",".join("?" for _ in chunk)
                        cur.execute(
                            f"DELETE FROM public_trades WHERE ticker = ? AND trade_id IN ({placeholders})",
                            [ticker, *chunk],
                        )
                        deleted += cur.rowcount
                cur.execute(
                    "UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?",
                    (ticker,),
                )
                self._conn.commit()
                return int(deleted)
            except Exception:
                self._conn.rollback()
                raise

    def prune_exported_market_books(self, ticker: str, max_id: int) -> int:
        """Delete closed market book_observations up to verified high-water-mark max_id, rolling back on error."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.execute("DELETE FROM book_observations WHERE ticker = ? AND id <= ?", (ticker, int(max_id)))
                deleted = cur.rowcount
                cur.execute(
                    "UPDATE observed_markets SET books_exported_and_pruned = 1 WHERE ticker = ?",
                    (ticker,),
                )
                self._conn.commit()
                return int(deleted)
            except Exception:
                self._conn.rollback()
                raise

    def iter_brti_observations_page(
        self,
        *,
        after_id: int,
        cutoff_source_ts_ms: int,
        limit: int = 20_000,
    ) -> list[dict[str, Any]]:
        """Read one bounded page of older BRTI rows (including raw_json) via isolated reader connection."""
        with self._read_lock:
            rows = self._read_conn.execute(
                """
                SELECT id, index_id, source_ts_ms, received_at_utc, value,
                       avg_60s_value, avg_60s_window_size,
                       final_15m_avg_value, final_15m_window_size, channel, raw_json
                FROM brti_observations
                WHERE id > ? AND source_ts_ms <= ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), int(cutoff_source_ts_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def iter_brti_observations_before(self, cutoff_source_ts_ms: int, limit: int = 20_000) -> list[dict[str, Any]]:
        return self.iter_brti_observations_page(after_id=0, cutoff_source_ts_ms=cutoff_source_ts_ms, limit=limit)

    def finalize_brti_parts_and_prune_page(
        self,
        *,
        manifests: Sequence[tuple[str, int, int, str]],
        min_id: int,
        max_id: int,
        cutoff_source_ts_ms: int,
    ) -> int:
        """Atomically record verified BRTI part-file manifests and prune that bounded ID page (rolls back on error)."""
        now = utc_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                for dataset_key, row_cnt, part_max_id, sha in manifests:
                    self._upsert_manifest_cur(
                        cur,
                        dataset_key=dataset_key,
                        row_count=row_cnt,
                        sha256=sha,
                        max_row_id=part_max_id,
                        pruned=True,
                        now_utc=now,
                    )
                cur.execute(
                    "DELETE FROM brti_observations WHERE id >= ? AND id <= ? AND source_ts_ms <= ?",
                    (int(min_id), int(max_id), int(cutoff_source_ts_ms)),
                )
                deleted = cur.rowcount
                self._conn.commit()
                return int(deleted)
            except Exception:
                self._conn.rollback()
                raise

    def prune_exported_brti_observations(self, max_id: int, cutoff_source_ts_ms: int) -> int:
        """Delete archived BRTI observations up to verified max_id & cutoff_source_ts_ms while keeping recent hot rows."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "DELETE FROM brti_observations WHERE id <= ? AND source_ts_ms <= ?",
                (int(max_id), int(cutoff_source_ts_ms)),
            )
            deleted = cur.rowcount
            self._conn.commit()
            return int(deleted)

    def iter_market_book_observations(self, ticker: str) -> list[dict[str, Any]]:
        """Return all raw book_observations rows for one market ticker via isolated reader connection."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM book_observations WHERE ticker = ? ORDER BY id ASC",
                (ticker,),
            ).fetchall()
            return [dict(r) for r in rows]

    def iter_market_public_trades(self, ticker: str) -> list[dict[str, Any]]:
        """Return all raw public_trades rows for one market ticker via isolated reader connection."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time ASC, trade_id ASC",
                (ticker,),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_auth_session(
        self,
        *,
        session_token_hash: str,
        username: str,
        csrf_token: str,
        created_at_utc: str,
        expires_at_utc: str,
        client_ip: str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_sessions (
                    session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip, revoked
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip),
            )
            self._conn.commit()

    def get_valid_auth_session(self, session_token_hash: str, now_utc: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip
                FROM auth_sessions
                WHERE session_token_hash = ? AND revoked = 0 AND expires_at_utc > ?
                """,
                (session_token_hash, now_utc),
            ).fetchone()
            return dict(row) if row else None

    def revoke_auth_session(self, session_token_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE auth_sessions SET revoked = 1 WHERE session_token_hash = ?",
                (session_token_hash,),
            )
            self._conn.commit()

    def record_login_attempt(self, *, client_ip: str, attempted_at_epoch: int, succeeded: bool) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_login_attempts (client_ip, attempted_at_epoch, succeeded)
                VALUES (?, ?, ?)
                """,
                (client_ip, attempted_at_epoch, int(succeeded)),
            )
            self._conn.commit()

    def count_recent_failed_logins(self, client_ip: str, since_epoch: int) -> int:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) FROM auth_login_attempts
                WHERE client_ip = ? AND attempted_at_epoch >= ? AND succeeded = 0
                """,
                (client_ip, since_epoch),
            ).fetchone()
            return int(row[0]) if row else 0

    def increment_counter(self, counter_name: str, delta: int = 1) -> None:
        if delta == 0:
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE system_counters
                SET value = value + ?, updated_at_utc = ?
                WHERE counter_name = ?
                """,
                (delta, utc_iso(), counter_name),
            )
            self._conn.commit()

    def register_experiment(
        self,
        *,
        experiment_id: str,
        name: str,
        phase: str,
        status: str,
        config_dict: dict[str, Any],
        notes: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO experiment_registry
                    (experiment_id, name, phase, status, created_at_utc, config_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    name = excluded.name,
                    phase = excluded.phase,
                    status = excluded.status,
                    config_json = excluded.config_json,
                    notes = excluded.notes
                """,
                (experiment_id, name, phase, status, utc_iso(), json.dumps(config_dict), notes),
            )
            self._conn.commit()

    def get_episode_counts_by_ticker(self, experiment_id: str | None = None) -> dict[str, int]:
        with self._read_lock:
            if experiment_id is not None:
                rows = self._read_conn.execute(
                    "SELECT ticker, COUNT(*) AS cnt FROM paper_episodes WHERE experiment_id = ? GROUP BY ticker",
                    (experiment_id,),
                ).fetchall()
            else:
                rows = self._read_conn.execute(
                    "SELECT ticker, COUNT(*) AS cnt FROM paper_episodes GROUP BY ticker"
                ).fetchall()
            return {str(r["ticker"]): int(r["cnt"]) for r in rows}

    def get_experiment_paper_state(self, experiment_id: str) -> dict[str, list[dict[str, Any]]]:
        """Load persisted episodes and orders for one experiment_id so PaperBroker recovers cleanly across restarts."""
        with self._read_lock:
            ep_rows = self._read_conn.execute(
                "SELECT * FROM paper_episodes WHERE experiment_id = ? ORDER BY opened_at_utc ASC, episode_id ASC",
                (experiment_id,),
            ).fetchall()
            ord_rows = self._read_conn.execute(
                "SELECT * FROM paper_orders WHERE experiment_id = ? ORDER BY submitted_at_utc ASC",
                (experiment_id,),
            ).fetchall()
            episodes = []
            for r in ep_rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json")) if item.get("details_json") else {}
                episodes.append(item)
            orders = []
            for r in ord_rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json")) if item.get("details_json") else {}
                orders.append(item)
            return {"episodes": episodes, "orders": orders}

    def get_all_open_paper_episodes(self) -> list[dict[str, Any]]:
        """Return all open paper_episodes across all experiments so cutover or delayed windows are drained."""
        with self._read_lock:
            rows = self._read_conn.execute(
                "SELECT * FROM paper_episodes WHERE state = 'open' ORDER BY opened_at_utc ASC"
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json")) if item.get("details_json") else {}
                out.append(item)
            return out

    @staticmethod
    def _upsert_order_cur(cur: sqlite3.Cursor, order: dict[str, Any]) -> None:
        cur.execute(
            """
            INSERT INTO paper_orders (
                intent_id, experiment_id, episode_id, ticker, side, side_action,
                requested_qty, filled_qty, limit_price, state,
                submitted_at_utc, arrival_due_utc, updated_at_utc, reason, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(intent_id) DO UPDATE SET
                filled_qty = excluded.filled_qty,
                state = excluded.state,
                updated_at_utc = excluded.updated_at_utc,
                details_json = excluded.details_json
            """,
            (
                order["intent_id"],
                order["experiment_id"],
                order["episode_id"],
                order["ticker"],
                order["side"],
                order["side_action"],
                order["requested_qty"],
                order["filled_qty"],
                order.get("limit_price"),
                order["state"],
                order["submitted_at_utc"],
                order["arrival_due_utc"],
                order["updated_at_utc"],
                order["reason"],
                json.dumps(order.get("details", {})),
            ),
        )

    @staticmethod
    def _upsert_episode_cur(cur: sqlite3.Cursor, ep: dict[str, Any]) -> None:
        cur.execute(
            """
            INSERT INTO paper_episodes (
                episode_id, experiment_id, ticker, side, state,
                opened_at_utc, closed_at_utc, committed_cash_usd,
                realized_net_proceeds_usd, open_quantity, total_fees_usd,
                exit_reason, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(episode_id) DO UPDATE SET
                state = excluded.state,
                closed_at_utc = excluded.closed_at_utc,
                committed_cash_usd = excluded.committed_cash_usd,
                realized_net_proceeds_usd = excluded.realized_net_proceeds_usd,
                open_quantity = excluded.open_quantity,
                total_fees_usd = excluded.total_fees_usd,
                exit_reason = excluded.exit_reason,
                details_json = excluded.details_json
            """,
            (
                ep["episode_id"],
                ep["experiment_id"],
                ep["ticker"],
                ep["side"],
                ep["state"],
                ep["opened_at_utc"],
                ep.get("closed_at_utc"),
                ep["committed_cash_usd"],
                ep["realized_net_proceeds_usd"],
                ep["open_quantity"],
                ep["total_fees_usd"],
                ep.get("exit_reason"),
                json.dumps(ep.get("details", {})),
            ),
        )

    def commit_paper_transition(
        self,
        *,
        orders: Sequence[dict[str, Any]] = (),
        episodes: Sequence[dict[str, Any]] = (),
        orders_submitted_delta: int = 0,
        fills_recorded_delta: int = 0,
        contracts_hundredths_delta: int = 0,
        completed_episodes_delta: int = 0,
        assign_completion_ordinal_for_experiment: str | None = None,
    ) -> int | None:
        """Atomically persist paper order(s), episode(s), completion ordinal, and statistical counters in one transaction."""
        now = utc_iso()
        assigned_ordinal: int | None = None
        with self._lock:
            cur = self._conn.cursor()
            try:
                if assign_completion_ordinal_for_experiment:
                    ord_key = f"completion_ordinal:{assign_completion_ordinal_for_experiment}"
                    row = cur.execute(
                        "SELECT value FROM system_counters WHERE counter_name = ?",
                        (ord_key,),
                    ).fetchone()
                    if row is None:
                        existing_closed = cur.execute(
                            "SELECT COUNT(*) FROM paper_episodes WHERE experiment_id = ? AND state = 'closed'",
                            (assign_completion_ordinal_for_experiment,),
                        ).fetchone()[0]
                        assigned_ordinal = int(existing_closed) + 1
                        cur.execute(
                            "INSERT INTO system_counters (counter_name, value, updated_at_utc) VALUES (?, ?, ?)",
                            (ord_key, assigned_ordinal, now),
                        )
                    else:
                        assigned_ordinal = int(row[0]) + 1
                        cur.execute(
                            "UPDATE system_counters SET value = ?, updated_at_utc = ? WHERE counter_name = ?",
                            (assigned_ordinal, now, ord_key),
                        )
                    for ep in episodes:
                        if ep.get("state") == "closed":
                            det = dict(ep.get("details") or {})
                            if det.get("completion_ordinal") is None:
                                det["completion_ordinal"] = assigned_ordinal
                                ep["details"] = det

                for ord_dict in orders:
                    self._upsert_order_cur(cur, ord_dict)
                for ep_dict in episodes:
                    self._upsert_episode_cur(cur, ep_dict)

                if orders_submitted_delta:
                    cur.execute(
                        "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'orders_submitted'",
                        (int(orders_submitted_delta), now),
                    )
                if fills_recorded_delta:
                    cur.execute(
                        "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'fills_recorded'",
                        (int(fills_recorded_delta), now),
                    )
                if contracts_hundredths_delta:
                    cur.execute(
                        "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'contracts_traded_hundredths'",
                        (int(contracts_hundredths_delta), now),
                    )
                    new_hund = cur.execute(
                        "SELECT value FROM system_counters WHERE counter_name = 'contracts_traded_hundredths'"
                    ).fetchone()[0]
                    cur.execute(
                        "UPDATE system_counters SET value = ?, updated_at_utc = ? WHERE counter_name = 'contracts_traded'",
                        (int(new_hund) // 100, now),
                    )
                if completed_episodes_delta:
                    cur.execute(
                        "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'completed_position_episodes'",
                        (int(completed_episodes_delta), now),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return assigned_ordinal

    def upsert_paper_order(self, order: dict[str, Any]) -> None:
        with self._lock:
            self._upsert_order_cur(self._conn.cursor(), order)
            self._conn.commit()

    def upsert_paper_episode(self, ep: dict[str, Any]) -> None:
        with self._lock:
            self._upsert_episode_cur(self._conn.cursor(), ep)
            self._conn.commit()

    def get_recent_paper_episodes(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM paper_episodes ORDER BY opened_at_utc DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(item)
            return out

    def insert_coordinator_decision(self, row: dict[str, Any]) -> None:
        p_t = row.get("p_target")
        e_ret = row.get("expected_net_return")
        if p_t is not None and not (isinstance(p_t, (int, float)) and abs(float(p_t)) < float("inf") and float(p_t) == float(p_t)):
            raise ValueError(f"Non-finite p_target in coordinator decision: {p_t!r}")
        if e_ret is not None and not (isinstance(e_ret, (int, float)) and abs(float(e_ret)) < float("inf") and float(e_ret) == float(e_ret)):
            raise ValueError(f"Non-finite expected_net_return in coordinator decision: {e_ret!r}")
        details_text = json.dumps(row.get("details", {}), allow_nan=False)
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO coordinator_decisions (
                        experiment_id, coordinator_version, ticker, decision_utc,
                        action, side, skip_reason, p_target, expected_net_return, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["experiment_id"],
                        row.get("coordinator_version", "unknown"),
                        row["ticker"],
                        row["decision_utc"],
                        row["action"],
                        row.get("side"),
                        row.get("skip_reason"),
                        p_t,
                        e_ret,
                        details_text,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_recent_coordinator_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM coordinator_decisions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(_sanitize_nonfinite_json(item))
            return out

    def get_recent_settled_for_features(self, before_utc: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ticker, open_time, close_time, settlement_ts, result
                FROM markets
                WHERE close_time IS NOT NULL
                  AND close_time <= ?
                  AND LOWER(TRIM(COALESCE(result, ''))) IN ('yes', 'no')
                  AND (
                      LOWER(TRIM(COALESCE(status, ''))) IN ('settled', 'finalized')
                      OR (TRIM(COALESCE(status, '')) = '' AND source_kind = 'historical_package')
                  )
                ORDER BY close_time DESC
                LIMIT ?
                """,
                (before_utc, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def iter_table_rows(self, table: str) -> list[dict[str, Any]]:
        allowed = {
            "markets",
            "minute_candles_descriptive",
            "book_observations",
            "public_trades",
        }
        if table not in allowed:
            raise ValueError(f"Unsupported export table: {table!r}")
        with self._read_lock:
            rows = self._read_conn.execute(f"SELECT * FROM {table}").fetchall()
            return [dict(r) for r in rows]
