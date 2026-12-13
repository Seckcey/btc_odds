"""Receipt-ordered offline WebSocket L2 + 1-second BRTI causal replay and single-variable research harness."""

from __future__ import annotations

import bisect
from collections import OrderedDict, deque
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import gzip
import hashlib
import heapq
import json
import math
import mmap
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Callable, Iterator, Sequence
import zlib

from .collectors.kalshi_http import (
    has_explicit_series_fee_multiplier,
    is_valid_kxbtc15m_ticker,
    parse_series_fee_multiplier,
)
from .collectors.ws_adapter import parse_cfbenchmarks_value_message, validated_brti_observation
from .config import ALLOWED_EXECUTION_MODE, ALLOWED_SERIES
from .coordinator import (
    FAIR_VALUE_SETTLEMENT_POLICY,
    StrategyCoordinator,
    _extract_market_strike_and_digits,
)
from .economics import (
    DEFAULT_TAPERED_PRICE_RANGES,
    ONE,
    ZERO,
    audit_entry_friction,
    net_buy_cost,
    to_decimal,
    validate_precision,
    walk_book_to_sell,
)
from .fair_value import (
    BrtiRingBuffer,
    compute_settlement_fair_value,
    evaluate_qualification_gate,
)
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import (
    _safe_segment,
    is_terminal_settled_market_row,
    normalized_terminal_market_result,
)
from .time_utils import parse_utc, utc_iso


def _round4(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def validate_replay_env_and_params(
    *,
    since_utc: str | None,
    until_utc: str | None,
    execution_latency_ms: object,
    depth_haircut_fraction: object,
    eval_min_interval_ms: object,
    balance_precision: object,
) -> tuple[datetime | None, datetime | None, int, Decimal, int, Decimal]:
    """Validate execution mode, series restriction, integer millisecond timings, haircut, and UTC window bounds."""
    exec_mode = os.environ.get("EXECUTION_MODE", ALLOWED_EXECUTION_MODE).strip()
    if exec_mode != ALLOWED_EXECUTION_MODE:
        raise ValueError(
            f"Live order execution is not authorized; EXECUTION_MODE must be {ALLOWED_EXECUTION_MODE!r}, got {exec_mode!r}"
        )
    series_tkr = os.environ.get("SERIES_TICKER", ALLOWED_SERIES).strip()
    if series_tkr != ALLOWED_SERIES:
        raise ValueError(f"Scope is strictly restricted to {ALLOWED_SERIES!r}; got {series_tkr!r}")

    if type(execution_latency_ms) is not int or execution_latency_ms < 0:
        raise ValueError(f"execution_latency_ms must be a non-negative integer, got {execution_latency_ms!r}")
    if type(eval_min_interval_ms) is not int or eval_min_interval_ms < 0:
        raise ValueError(f"eval_min_interval_ms must be a non-negative integer, got {eval_min_interval_ms!r}")

    haircut_dec = to_decimal(depth_haircut_fraction)
    if not (ZERO < haircut_dec <= ONE):
        raise ValueError(f"depth_haircut_fraction must be in (0, 1], got {depth_haircut_fraction!r}")
    prec_dec = validate_precision(balance_precision)

    since_dt: datetime | None = None
    if since_utc is not None:
        since_dt = parse_utc(since_utc)
        if since_dt is None:
            raise ValueError(f"Invalid since_utc timestamp: {since_utc!r}")
    until_dt: datetime | None = None
    if until_utc is not None:
        until_dt = parse_utc(until_utc)
        if until_dt is None:
            raise ValueError(f"Invalid until_utc timestamp: {until_utc!r}")
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise ValueError(f"since_utc ({since_utc}) must be <= until_utc ({until_utc})")

    return since_dt, until_dt, execution_latency_ms, haircut_dec, eval_min_interval_ms, prec_dec


MAX_PLAUSIBLE_EXCHANGE_TS_MS = 4_102_444_800_000  # 2100-01-01T00:00:00Z
MIN_PLAUSIBLE_EXCHANGE_TS_MS = 946_684_800_000  # 2000-01-01T00:00:00Z
MAX_PLAUSIBLE_BOOK_QTY = Decimal("1000000000")


class ReplayArchiveError(ValueError):
    """Structured error raised when a raw replay partition (such as a truncated .jsonl.gz) is unreadable."""

    def __init__(self, *, path: Path, reason: str) -> None:
        self.path = Path(path)
        self.reason = str(reason)
        super().__init__(f"Unreadable raw replay partition {self.path}: {self.reason}")

    def to_dict(self) -> dict[str, str]:
        return {
            "error": str(self),
            "error_type": "replay_archive_damage",
            "path": str(self.path),
            "reason": self.reason,
        }


def _sha256_file_and_prefix(path: Path, prefix_len: int = 100) -> tuple[int, bytes, str]:
    h = hashlib.sha256()
    total = 0
    prefix = bytearray()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            if len(prefix) < prefix_len:
                need = prefix_len - len(prefix)
                prefix.extend(chunk[:need])
            h.update(chunk)
            total += len(chunk)
    return total, bytes(prefix), h.hexdigest()


def _read_sqlite_file_stamp(
    db_file: Path,
    wal_file: Path,
    shm_file: Path | None = None,
) -> tuple[int, bytes, int, bytes]:
    db_st = db_file.stat()
    with db_file.open("rb") as fh_db:
        db_hdr = fh_db.read(100)
    wal_sz = 0
    wal_hdr = b""
    if wal_file.is_file():
        wal_sz = wal_file.stat().st_size
        if wal_sz > 0:
            with wal_file.open("rb") as fh_wal:
                wal_hdr = fh_wal.read(32)
    return db_st.st_size, db_hdr, wal_sz, wal_hdr


def _read_shm_index_stamp(shm_file: Path) -> tuple[bool, bytes]:
    """Read SQLite's 136-byte `-shm` WalIndexHdr + WalCkptInfo via ACCESS_READ mmap (`iChange` & 64-bit `aSalt` advance monotonically on every commit/checkpoint)."""
    if not shm_file.is_file():
        return False, b""
    with shm_file.open("rb") as fh_shm:
        shm_sz = os.fstat(fh_shm.fileno()).st_size
        if shm_sz >= 136:
            with mmap.mmap(fh_shm.fileno(), 136, access=mmap.ACCESS_READ) as mm:
                return True, bytes(mm[:136])
        return True, fh_shm.read(136)


@contextlib.contextmanager
def _acquire_sqlite_shared_read_lock(db_file: Path) -> Iterator[None]:
    """Hold SQLite's non-blocking SHARED_FIRST (0x40000064..510) byte-range read lock without writing or creating sidecars.

    On POSIX, holds the fcntl.lockf reservation in a dedicated forked descriptor table so subsequent path-based
    opens/closes in the parent process never release the kernel record lock early.
    """
    if os.name == "nt":
        fh = db_file.open("rb")
        locked_win = False
        win_handle: Any = None
        ov_ref: Any = None
        k32: Any = None
        try:
            import ctypes
            from ctypes import wintypes
            import msvcrt

            class _OVERLAPPED(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_void_p),
                    ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", ctypes.c_void_p),
                ]

            k32 = ctypes.windll.kernel32
            k32.LockFileEx.argtypes = [
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(_OVERLAPPED),
            ]
            k32.LockFileEx.restype = wintypes.BOOL
            k32.UnlockFileEx.argtypes = [
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(_OVERLAPPED),
            ]
            k32.UnlockFileEx.restype = wintypes.BOOL
            win_handle = ctypes.c_void_p(msvcrt.get_osfhandle(fh.fileno()))
            ov_ref = _OVERLAPPED()
            ov_ref.Offset = 0x40000064
            ov_ref.OffsetHigh = 0
            if not k32.LockFileEx(win_handle, 0x00000001, 0, 510, 0, ctypes.byref(ov_ref)):
                error = ctypes.GetLastError()
                if error == 33:  # ERROR_LOCK_VIOLATION
                    raise BlockingIOError("SQLite exclusive write lock")
                raise ctypes.WinError(error)
            locked_win = True
            yield
        finally:
            try:
                if locked_win and k32 is not None and win_handle is not None and ov_ref is not None:
                    k32.UnlockFileEx(win_handle, 0, 510, 0, ctypes.byref(ov_ref))
            finally:
                fh.close()
        return

    import fcntl

    if hasattr(os, "fork"):
        fh_p = db_file.open("rb")
        ready_r, ready_w = os.pipe()
        hold_r, hold_w = os.pipe()
        pid = -1
        try:
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(ready_r)
                    os.close(hold_w)
                    try:
                        fcntl.lockf(fh_p.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB, 510, 0x40000064)
                    except OSError as exc:
                        with contextlib.suppress(OSError):
                            code = "busy" if isinstance(exc, (PermissionError, BlockingIOError)) else "error"
                            os.write(ready_w, f"{code}:{exc}".encode("utf-8", errors="replace")[:240])
                        os._exit(1)
                    os.write(ready_w, b"K")
                    os.close(ready_w)
                    while True:
                        chunk = os.read(hold_r, 16)
                        if not chunk:
                            break
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.lockf(fh_p.fileno(), fcntl.LOCK_UN, 510, 0x40000064)
                    with contextlib.suppress(Exception):
                        fh_p.close()
                    with contextlib.suppress(OSError):
                        os.close(hold_r)
                os._exit(0)
            fh_p.close()
            os.close(ready_w)
            ready_w = -1
            os.close(hold_r)
            hold_r = -1
            msg_bytes = b""
            while True:
                part = os.read(ready_r, 256)
                if not part:
                    break
                msg_bytes += part
            os.close(ready_r)
            ready_r = -1
            if msg_bytes != b"K":
                with contextlib.suppress(OSError):
                    os.close(hold_w)
                    hold_w = -1
                with contextlib.suppress(ChildProcessError, OSError):
                    os.waitpid(pid, 0)
                pid = -1
                detail = msg_bytes.decode("utf-8", errors="replace")
                if detail.startswith("busy:"):
                    raise BlockingIOError(detail)
                raise sqlite3.OperationalError(
                    f"SQLite database currently holds an exclusive write lock during snapshot read: {detail}"
                )
            yield
        finally:
            for fd_tmp in (ready_r, ready_w, hold_r, hold_w):
                if fd_tmp >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd_tmp)
            with contextlib.suppress(Exception):
                fh_p.close()
            if pid > 0:
                with contextlib.suppress(ChildProcessError, OSError):
                    os.waitpid(pid, 0)
        return

    fh_fb = db_file.open("rb")
    locked_posix = False
    try:
        fcntl.lockf(fh_fb.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB, 510, 0x40000064)
        locked_posix = True
        yield
    finally:
        try:
            if locked_posix:
                with contextlib.suppress(OSError):
                    fcntl.lockf(fh_fb.fileno(), fcntl.LOCK_UN, 510, 0x40000064)
        finally:
            fh_fb.close()


@contextlib.contextmanager
def _hold_readonly_share_guard_if_quiescent(db_file: Path, *, has_sidecars: bool) -> Iterator[None]:
    """On Windows, hold a zero-write FILE_SHARE_READ handle when quiescent, falling back to SQLite SHARED_FIRST read lock if a handle is pre-opened."""
    if os.name != "nt" or has_sidecars:
        yield
        return
    handle: int | None = None
    h_val: Any = None
    kernel32: Any = None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        generic_read = 0x80000000
        file_share_read = 0x00000001
        open_existing = 3
        file_attribute_normal = 0x00000080
        invalid_handle = ctypes.c_void_p(-1).value
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = wintypes.BOOL
        h_val = kernel32.CreateFileW(
            str(db_file),
            generic_read,
            file_share_read,
            None,
            open_existing,
            file_attribute_normal,
            None,
        )
        if h_val is not None and h_val != invalid_handle and h_val != 0:
            handle = int(h_val)
    except Exception:
        handle = None
    if handle is None:
        # A write-capable handle is already open before WAL sidecars exist: enforce SQLite SHARED_FIRST read lock
        # so the writer cannot exclusively overwrite in DELETE mode or unlink -shm/-wal via close() mid-copy!
        with _acquire_sqlite_shared_read_lock(db_file):
            yield
        return
    try:
        yield
    finally:
        if kernel32 is not None:
            try:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass


def _copy_file_stream(src: Path, dst: Path) -> None:
    with src.open("rb") as f_src, dst.open("wb") as f_dst:
        shutil.copyfileobj(f_src, f_dst, length=1024 * 1024)


_ROLLBACK_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"


class ReadOnlyReplayStore:
    """Snapshot-isolated query-only SQLite reader leaving zero -wal/-shm sidecars in the source directory."""

    def __init__(self, db_path: Path) -> None:
        resolved = Path(db_path).resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"SQLite database file does not exist: {resolved}")
        self.db_path = resolved
        self._tmp_dir: tempfile.TemporaryDirectory[str] | None = tempfile.TemporaryDirectory(prefix="kbl_ro_snap_")
        snap_root = Path(self._tmp_dir.name)
        snap_db = snap_root / "snapshot.sqlite3"
        wal_src = Path(f"{resolved}-wal")
        shm_src = Path(f"{resolved}-shm")
        jrn_src = Path(f"{resolved}-journal")

        last_err: Exception | None = None
        conn: sqlite3.Connection | None = None
        for _attempt in range(8):
            cand: sqlite3.Connection | None = None
            shm_pin: Any = None
            try:
                shm_exists_1 = shm_src.is_file()
                shm_hdr_1 = b""
                shm_sz_1 = 0
                if shm_exists_1:
                    shm_pin = shm_src.open("rb")
                    shm_sz_1 = os.fstat(shm_pin.fileno()).st_size
                    if shm_sz_1 >= 136:
                        with mmap.mmap(shm_pin.fileno(), 136, access=mmap.ACCESS_READ) as mm_1:
                            shm_hdr_1 = bytes(mm_1[:136])
                    else:
                        shm_hdr_1 = shm_pin.read(136)
                if shm_exists_1 and shm_sz_1 < 136:
                    raise sqlite3.OperationalError(
                        "SQLite -shm sidecar is smaller than 136-byte WalIndexHdr; waiting for complete WAL index initialization"
                    )
                has_wal_sidecars_1 = shm_exists_1 or wal_src.exists()
                with resolved.open("rb") as fh_probe:
                    probe_hdr = fh_probe.read(100)
                mode = probe_hdr[18:20]
                if mode not in (b"\x01\x01", b"\x02\x02"):
                    raise sqlite3.OperationalError("Invalid SQLite journal mode in database header")
                is_wal_mode_db = mode == b"\x02\x02"
                active_hot_delete_jrn = False
                with contextlib.ExitStack() as locks:
                    # PERSIST leaves large, zero-header journals even after a clean commit.
                    # Only a real lock conflict can justify recovering a live spill on the copy.
                    use_sidecars = is_wal_mode_db and has_wal_sidecars_1
                    try:
                        locks.enter_context(_hold_readonly_share_guard_if_quiescent(resolved, has_sidecars=use_sidecars))
                        if os.name != "nt" or (use_sidecars and not shm_exists_1):
                            locks.enter_context(_acquire_sqlite_shared_read_lock(resolved))
                    except (PermissionError, BlockingIOError):
                        if is_wal_mode_db or not jrn_src.is_file() or jrn_src.stat().st_size < 512:
                            raise
                        with jrn_src.open("rb") as journal:
                            active_hot_delete_jrn = journal.read(8) == _ROLLBACK_MAGIC
                        if not active_hot_delete_jrn:
                            raise
                    db_sz_1, db_hdr_1, wal_sz_1, wal_hdr_1 = _read_sqlite_file_stamp(resolved, wal_src, shm_src)
                    if db_hdr_1[18:20] != mode:
                        raise sqlite3.OperationalError("SQLite journal mode changed before snapshot")
                    jrn_sz_1 = jrn_src.stat().st_size if jrn_src.is_file() else 0

                    if _attempt == 0:
                        shutil.copyfile(resolved, snap_db)
                    else:
                        _copy_file_stream(resolved, snap_db)

                    snap_wal = Path(f"{snap_db}-wal")
                    snap_jrn = Path(f"{snap_db}-journal")
                    has_wal = wal_src.is_file() and wal_src.stat().st_size > 0
                    if has_wal:
                        if _attempt == 0:
                            shutil.copyfile(wal_src, snap_wal)
                        else:
                            _copy_file_stream(wal_src, snap_wal)
                    elif snap_wal.exists():
                        snap_wal.unlink()

                    has_jrn = jrn_src.is_file() and jrn_src.stat().st_size > 0
                    if has_jrn:
                        _copy_file_stream(jrn_src, snap_jrn)
                    elif snap_jrn.exists():
                        snap_jrn.unlink()

                    # Full-file cryptographic SHA-256 + WalIndexHdr (`-shm` iChange/aSalt) consistency barrier:
                    # catches inter-file checkpoints, single within-copy checkpoints, AND multi-commit A->B->A->B cycles!
                    snap_db_sz, _, snap_db_sha = _sha256_file_and_prefix(snap_db, 100)
                    src_db_sz_2, db_hdr_2, src_db_sha_2 = _sha256_file_and_prefix(resolved, 100)
                    if shm_pin is not None and shm_sz_1 >= 136:
                        with mmap.mmap(shm_pin.fileno(), 136, access=mmap.ACCESS_READ) as mm_2:
                            shm_hdr_pin_2 = bytes(mm_2[:136])
                    elif shm_pin is not None:
                        shm_pin.seek(0)
                        shm_hdr_pin_2 = shm_pin.read(136)
                    else:
                        shm_hdr_pin_2 = b""
                    shm_exists_2, shm_hdr_2 = _read_shm_index_stamp(shm_src)

                    wal_sz_2 = 0
                    wal_hdr_2 = b""
                    wal_sha_2 = ""
                    if wal_src.is_file():
                        wal_sz_2, wal_hdr_2, wal_sha_2 = _sha256_file_and_prefix(wal_src, 32)
                    snap_wal_sha = _sha256_file_and_prefix(snap_wal, 32)[2] if has_wal and snap_wal.is_file() else ""

                    jrn_sz_2 = 0
                    jrn_sha_2 = ""
                    jrn_hdr_2 = b""
                    if jrn_src.is_file():
                        jrn_sz_2, jrn_hdr_2, jrn_sha_2 = _sha256_file_and_prefix(jrn_src, 32)
                    snap_jrn_sha = _sha256_file_and_prefix(snap_jrn, 32)[2] if has_jrn and snap_jrn.is_file() else ""

                if (
                    db_sz_1 != src_db_sz_2
                    or db_hdr_2[18:20] != mode
                    or (active_hot_delete_jrn and jrn_hdr_2[:8] != _ROLLBACK_MAGIC)
                    or snap_db_sz != src_db_sz_2
                    or db_hdr_1 != db_hdr_2
                    or snap_db_sha != src_db_sha_2
                    or shm_exists_1 != shm_exists_2
                    or shm_hdr_1 != shm_hdr_2
                    or (shm_exists_1 and shm_hdr_1 != shm_hdr_pin_2)
                    or wal_sz_1 != wal_sz_2
                    or wal_hdr_1[:24] != wal_hdr_2[:24]
                    or (has_wal and snap_wal_sha != wal_sha_2)
                    or (not has_wal and wal_sz_2 > 0)
                    or jrn_sz_1 != jrn_sz_2
                    or (has_jrn and snap_jrn_sha != jrn_sha_2)
                    or (not has_jrn and jrn_sz_2 > 0)
                ):
                    raise sqlite3.OperationalError(
                        "Concurrent SQLite checkpoint or byte-level file mutation detected during snapshot copy"
                    )

                if has_jrn:
                    # Roll back spilled uncommitted pages inside our isolated temp copy before opening immutable read-only
                    rec_conn = sqlite3.connect(str(snap_db), timeout=15.0)
                    try:
                        rec_conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                    finally:
                        rec_conn.close()

                uri = (
                    f"{snap_db.resolve().as_uri()}?mode=ro"
                    if has_wal
                    else f"{snap_db.resolve().as_uri()}?mode=ro&immutable=1"
                )
                cand = sqlite3.connect(uri, uri=True, timeout=15.0, check_same_thread=False)
                cand.row_factory = sqlite3.Row
                cand.execute("PRAGMA query_only = ON")
                cand.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                conn = cand
                cand = None
                break
            except (sqlite3.Error, OSError) as exc:
                if cand is not None:
                    try:
                        cand.close()
                    except Exception:
                        pass
                last_err = exc
                time.sleep(0.01)
            finally:
                if shm_pin is not None:
                    try:
                        shm_pin.close()
                    except Exception:
                        pass

        if conn is None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None
            raise sqlite3.DatabaseError(f"Unable to open consistent read-only SQLite snapshot of {resolved}: {last_err}")
        self._conn = conn

    def __enter__(self) -> ReadOnlyReplayStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._conn.close()
        finally:
            if self._tmp_dir is not None:
                self._tmp_dir.cleanup()
                self._tmp_dir = None

    def _table_exists(self, table_name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def get_observed_market_tickers(self) -> list[str]:
        tickers: set[str] = set()
        if self._table_exists("observed_markets"):
            for r in self._conn.execute("SELECT ticker FROM observed_markets").fetchall():
                if r[0]:
                    tickers.add(str(r[0]))
        if self._table_exists("markets"):
            for r in self._conn.execute(
                "SELECT ticker FROM markets WHERE COALESCE(source_kind, '') != 'historical_package'"
            ).fetchall():
                if r[0]:
                    tickers.add(str(r[0]))
        return sorted(tickers)

    def get_market(self, ticker: str) -> dict[str, Any] | None:
        if not self._table_exists("markets"):
            return None
        row = self._conn.execute("SELECT * FROM markets WHERE ticker = ?", (ticker,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["price_ranges"] = json.loads(item["price_ranges_json"]) if item.get("price_ranges_json") else None
        item["anomaly_flags"] = json.loads(item["anomaly_flags_json"]) if item.get("anomaly_flags_json") else []
        return item

    def iter_brti_observations_paginated(
        self,
        start_utc: str,
        end_utc: str,
        *,
        page_size: int = 1000,
    ) -> Iterator[dict[str, Any]]:
        if not self._table_exists("brti_observations"):
            return
        yield from _paginate_brti_sql_connection(self._conn, None, start_utc, end_utc, page_size=page_size)

    def get_series_fee_provenance_rows(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        sessions: list[dict[str, Any]] = []
        if self._table_exists("collector_sessions"):
            sessions = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT session_id, started_at_utc FROM collector_sessions ORDER BY started_at_utc ASC"
                ).fetchall()
            ]
        health: list[dict[str, Any]] = []
        if self._table_exists("data_health_events"):
            health = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT session_id, created_at_utc, event_type, details_json
                    FROM data_health_events
                    WHERE source = 'kalshi_series'
                    ORDER BY created_at_utc ASC, id ASC
                    """
                ).fetchall()
            ]
        return sessions, health


def _paginate_brti_sql_connection(
    conn: sqlite3.Connection,
    lock: Any | None,
    start_utc: str,
    end_utc: str,
    *,
    page_size: int = 1000,
) -> Iterator[dict[str, Any]]:
    """Stream BRTI rows in `(received_at_utc ASC, id ASC)` order via keyset pagination.

    Uses `idx_brti_obs_received_at_id` with zero temp B-tree sort on databases initialized with the current
    `OperationalStore` schema; preserves strictly read-only schema parity on legacy pre-index archives.
    """
    cursor_ts = start_utc
    cursor_id = -1
    first_page = True
    while True:
        if first_page:
            sql = """
                SELECT id, index_id, channel, source_ts_ms, received_at_utc, value, avg_60s_value, raw_json
                FROM brti_observations
                WHERE received_at_utc >= ? AND received_at_utc <= ?
                ORDER BY received_at_utc ASC, id ASC
                LIMIT ?
            """
            params: tuple[Any, ...] = (start_utc, end_utc, page_size)
        else:
            sql = """
                SELECT id, index_id, channel, source_ts_ms, received_at_utc, value, avg_60s_value, raw_json
                FROM brti_observations
                WHERE received_at_utc >= ?
                  AND received_at_utc <= ?
                  AND (received_at_utc > ? OR id > ?)
                ORDER BY received_at_utc ASC, id ASC
                LIMIT ?
            """
            params = (cursor_ts, end_utc, cursor_ts, cursor_id, page_size)

        if lock is not None:
            with lock:
                rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        if not rows:
            break
        first_page = False
        for r in rows:
            cursor_ts = str(r["received_at_utc"])
            cursor_id = int(r["id"])
            yield r
        if len(rows) < page_size:
            break


def validate_ws_replay_output_path(
    output_path: Path,
    *,
    data_root: Path,
    db_path: Path,
    raw_dir: Path,
) -> Path:
    """Reject `--output` paths that collide with, hard-link to, or reside inside protected data directories."""
    out_resolved = Path(output_path).resolve()
    db_resolved = Path(db_path).resolve()
    raw_resolved = Path(raw_dir).resolve()
    root_resolved = Path(data_root).resolve()
    state_resolved = (root_resolved / "state").resolve()
    parquet_resolved = (root_resolved / "parquet").resolve()

    if out_resolved.exists() and out_resolved.is_dir():
        raise ValueError(f"Output path points to a directory: {out_resolved}")

    for protected_dir in (raw_resolved, state_resolved, parquet_resolved, db_resolved.parent):
        if out_resolved == protected_dir or protected_dir in out_resolved.parents:
            raise ValueError(
                f"Refusing to write replay report inside protected data directory ({protected_dir}): {out_resolved}"
            )

    forbidden_files = [
        db_resolved,
        Path(f"{db_resolved}-wal"),
        Path(f"{db_resolved}-shm"),
        Path(f"{db_resolved}-journal"),
    ]
    for fb in forbidden_files:
        if out_resolved == fb:
            raise ValueError(f"Refusing to overwrite SQLite database or sidecar file: {out_resolved}")
        if out_resolved.exists() and fb.exists():
            try:
                if os.path.samefile(out_resolved, fb):
                    raise ValueError(f"Refusing to overwrite aliased SQLite file: {out_resolved}")
            except OSError:
                pass

    if out_resolved.exists():
        st_out = out_resolved.stat()
        if st_out.st_nlink > 1:
            raise ValueError(f"Refusing to write to multiply-linked destination file (nlink={st_out.st_nlink}): {out_resolved}")
        for protected_dir in (raw_resolved, state_resolved, parquet_resolved):
            if not protected_dir.is_dir():
                continue
            for root_s, _, files_s in os.walk(protected_dir):
                for fname in files_s:
                    cand_p = Path(root_s) / fname
                    try:
                        if os.path.samefile(out_resolved, cand_p):
                            raise ValueError(f"Refusing to overwrite hard-linked protected input file: {cand_p}")
                    except OSError:
                        continue
    return out_resolved


def atomic_write_replay_output(output_path: Path, text: str) -> None:
    """Write report to an exclusively created new inode and atomically replace directory entry without truncating aliases."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.tmp.",
        dir=str(output_path.parent),
        text=True,
    )
    tmp_p = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_p, output_path)
    except Exception:
        try:
            tmp_p.unlink()
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class WsReplayArm:
    """Frozen single-variable research arm evaluated causally against the live exp_004 control."""

    name: str
    description: str
    contracts: Decimal = Decimal("100")
    min_seconds_remaining_to_enter: float = float(FAIR_VALUE_SETTLEMENT_POLICY.min_seconds_remaining_to_enter)
    max_seconds_remaining_to_enter: float = float(FAIR_VALUE_SETTLEMENT_POLICY.max_seconds_remaining_to_enter or 46.0)
    min_seconds_elapsed: float = float(FAIR_VALUE_SETTLEMENT_POLICY.min_seconds_elapsed)
    min_locked_settlement_ticks: int = FAIR_VALUE_SETTLEMENT_POLICY.min_locked_settlement_ticks
    max_locked_settlement_ticks: int = FAIR_VALUE_SETTLEMENT_POLICY.max_locked_settlement_ticks
    min_entry_ask: Decimal = FAIR_VALUE_SETTLEMENT_POLICY.min_entry_ask or Decimal("0.5500")
    max_entry_ask: Decimal = FAIR_VALUE_SETTLEMENT_POLICY.max_entry_ask or Decimal("0.9850")
    max_spread_dollars: Decimal = FAIR_VALUE_SETTLEMENT_POLICY.max_spread_dollars or Decimal("0.0060")
    tick_grid_aware_spread: bool = False
    min_projected_gap_usd: float = FAIR_VALUE_SETTLEMENT_POLICY.min_projected_gap_usd
    min_required_flip_move_usd: float | None = FAIR_VALUE_SETTLEMENT_POLICY.min_required_flip_move_usd
    min_abs_z_score: float | None = None
    min_fair_value_edge: float = FAIR_VALUE_SETTLEMENT_POLICY.min_fair_value_edge
    fair_value_exit_margin: float = FAIR_VALUE_SETTLEMENT_POLICY.fair_value_exit_margin
    max_book_age_seconds: float = FAIR_VALUE_SETTLEMENT_POLICY.max_book_age_seconds
    enforce_macro_blackout: bool = FAIR_VALUE_SETTLEMENT_POLICY.enforce_macro_blackout


DEFAULT_WS_REPLAY_ARMS: tuple[WsReplayArm, ...] = (
    WsReplayArm(
        name="control_exp004",
        description="Frozen live exp_004 baseline (2.5-46s left, 15-57 locked ticks, <=0.6c spread, >=$50 flip move)",
    ),
    WsReplayArm(
        name="spread_grid_fix_only",
        description="Single-variable fix: allow 1-tick (<=1.0c) spread on $0.10-$0.90 1c grid while keeping <=0.6c above $0.90",
        tick_grid_aware_spread=True,
    ),
    WsReplayArm(
        name="vol_scaled_2sigma_only",
        description="Single-variable fix: replace rigid $50 flip distance with volatility-and-time-scaled |z| >= 2.0 sigma",
        min_required_flip_move_usd=None,
        min_abs_z_score=2.0,
    ),
    WsReplayArm(
        name="timing_30_60s_only",
        description="Single-variable timing shift: 30-60s remaining (0-30 locked settlement ticks)",
        min_seconds_remaining_to_enter=30.0,
        max_seconds_remaining_to_enter=60.0,
        min_seconds_elapsed=840.0,
        min_locked_settlement_ticks=0,
        max_locked_settlement_ticks=30,
    ),
    WsReplayArm(
        name="timing_60_120s_only",
        description="Single-variable timing shift: 60-120s remaining (0 locked ticks, pre-lock minute)",
        min_seconds_remaining_to_enter=60.0,
        max_seconds_remaining_to_enter=120.0,
        min_seconds_elapsed=780.0,
        min_locked_settlement_ticks=0,
        max_locked_settlement_ticks=0,
    ),
    WsReplayArm(
        name="timing_2m_5m_only",
        description="Single-variable timing shift: 120-300s (2-5m) remaining",
        min_seconds_remaining_to_enter=120.0,
        max_seconds_remaining_to_enter=300.0,
        min_seconds_elapsed=600.0,
        min_locked_settlement_ticks=0,
        max_locked_settlement_ticks=0,
    ),
    WsReplayArm(
        name="timing_5m_10m_only",
        description="Single-variable timing shift: 300-600s (5-10m) remaining",
        min_seconds_remaining_to_enter=300.0,
        max_seconds_remaining_to_enter=600.0,
        min_seconds_elapsed=300.0,
        min_locked_settlement_ticks=0,
        max_locked_settlement_ticks=0,
    ),
)

CALIBRATION_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("0.50_to_0.70", 0.50, 0.70),
    ("0.70_to_0.85", 0.70, 0.85),
    ("0.85_to_0.92", 0.85, 0.92),
    ("0.92_to_0.96", 0.92, 0.96),
    ("0.96_to_0.99", 0.96, 0.99),
    ("0.99_to_1.00", 0.99, 1.000001),
)


class _SessionRanker:
    """Retained compatibility token; tie groups now resolve topologically without global session re-ranking."""


def _resolve_tie_group_order(
    items: list[tuple[str, str, int, int, int, Any]],
) -> list[tuple[str, Any]]:
    """Resolve an exact-UTC timestamp tie group preserving stream order and every same-session monotonic_ns constraint.

    Each element of `items` is `(kind, session_id, monotonic_ns, stream_priority, stream_ord, payload)`.
    """
    n = len(items)
    if n <= 1:
        return [(it[0], it[5]) for it in items]

    adj: list[set[int]] = [set() for _ in range(n)]
    indeg = [0] * n

    def _add_edge(u: int, v: int) -> None:
        if u != v and v not in adj[u]:
            adj[u].add(v)
            indeg[v] += 1

    # 1) Same-session positive monotonic_ns constraints ALWAYS take precedence (true causal clock within one process)
    by_sess: dict[str, list[int]] = {}
    for idx, (_, sess, mono, s_prio, s_ord, _) in enumerate(items):
        if sess and mono > 0:
            by_sess.setdefault(sess, []).append(idx)
    for s_indices in by_sess.values():
        if len(s_indices) > 1:
            s_sorted = sorted(s_indices, key=lambda i: (items[i][2], items[i][3], items[i][4], i))
            for a_i, b_i in zip(s_sorted, s_sorted[1:]):
                _add_edge(a_i, b_i)

    # 2) Within each stream (e.g. within OB or within BRTI), preserve stream arrival order across different/unclocked sessions
    #    unless doing so would contradict an established same-session monotonic path.
    def _reachable(src: int, dst: int) -> bool:
        stack = [src]
        seen = {src}
        while stack:
            cur = stack.pop()
            if cur == dst:
                return True
            for nxt in adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return False

    by_stream: dict[str, list[int]] = {}
    for idx, (kind, _, _, _, _, _) in enumerate(items):
        by_stream.setdefault(kind, []).append(idx)
    for k_indices in by_stream.values():
        for a_i, b_i in zip(k_indices, k_indices[1:]):
            if not _reachable(b_i, a_i):
                _add_edge(a_i, b_i)

    # Kahn's topological sort breaking unconstrained cross-session ties by (stream_priority, stream_ord, index)
    ready: list[tuple[int, int, int]] = [
        (items[i][3], items[i][4], i) for i in range(n) if indeg[i] == 0
    ]
    heapq.heapify(ready)
    out: list[tuple[str, Any]] = []
    emitted: set[int] = set()
    while ready:
        _, _, u = heapq.heappop(ready)
        if u in emitted:
            continue
        emitted.add(u)
        out.append((items[u][0], items[u][5]))
        for v in sorted(adj[u]):
            indeg[v] -= 1
            if indeg[v] == 0:
                heapq.heappush(ready, (items[v][3], items[v][4], v))

    if len(out) < n:
        for i in range(n):
            if i not in emitted:
                out.append((items[i][0], items[i][5]))
    return out


def _chronological_raw_paths(paths: Sequence[Path]) -> list[Path]:
    """Order raw .jsonl.gz sealed prefixes ahead of .jsonl live suffixes within each date=YYYY-MM-DD partition."""
    valid = [p for p in paths if p.name.endswith((".jsonl", ".jsonl.gz"))]
    return sorted(
        valid,
        key=lambda p: (
            p.parent.parent.name,
            0 if p.name.endswith(".gz") else 1,
            p.name,
        ),
    )


_PATH_MALFORMED_SINKS: dict[Path, Callable[[Path, int], None]] = {}


def _register_path_malformed_sink(path: Path, cb: Callable[[Path, int], None]) -> list[Path]:
    keys = [path]
    try:
        res_p = path.resolve()
        if res_p != path:
            keys.append(res_p)
    except OSError:
        pass
    if path.name.endswith(".jsonl"):
        gz_p = path.with_name(path.name + ".gz")
        keys.append(gz_p)
        try:
            keys.append(gz_p.resolve())
        except OSError:
            pass
    for k in keys:
        _PATH_MALFORMED_SINKS[k] = cb
    return keys


def _unregister_path_malformed_sink(keys: list[Path], cb: Callable[[Path, int], None]) -> None:
    for k in keys:
        if _PATH_MALFORMED_SINKS.get(k) is cb:
            _PATH_MALFORMED_SINKS.pop(k, None)


def _record_unique_damaged_line(
    diag_counters: dict[str, Any] | None,
    counter_key: str,
    target_path: Path,
    phys_line_no: int,
) -> bool:
    """Count each physical damaged `(resolved_path, line_no)` at most once across index and stream readers."""
    if diag_counters is None:
        return True
    seen_set = diag_counters.get("_seen_damaged_lines")
    if isinstance(seen_set, set):
        try:
            norm_p = target_path.resolve()
        except OSError:
            norm_p = target_path
        sig = (norm_p, int(phys_line_no))
        if sig in seen_set:
            return False
        seen_set.add(sig)
    diag_counters[counter_key] = int(diag_counters.get(counter_key, 0)) + 1
    return True


def _iter_jsonl_records_with_meta(path: Path) -> Iterator[tuple[Path, int, dict[str, Any]]]:
    for _attempt in range(2):
        target = path
        if not target.exists():
            gz_alt = target.with_name(target.name + ".gz") if target.name.endswith(".jsonl") else None
            if gz_alt is not None and gz_alt.exists():
                target = gz_alt
            else:
                return
        sink = _PATH_MALFORMED_SINKS.get(target) or _PATH_MALFORMED_SINKS.get(path)
        if sink is None:
            try:
                sink = _PATH_MALFORMED_SINKS.get(target.resolve())
            except OSError:
                sink = None
        is_gz = target.name.endswith(".gz")
        opener = gzip.open if is_gz else Path.open
        try:
            phys_line_no = 0
            with opener(target, "rb") as handle:
                for raw_bytes in handle:
                    phys_line_no += 1
                    stripped_b = raw_bytes.strip()
                    if not stripped_b:
                        continue
                    try:
                        line = stripped_b.decode("utf-8")
                    except UnicodeDecodeError:
                        if sink is not None:
                            sink(target, phys_line_no)
                        continue
                    try:
                        rec = json.loads(line)
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        if sink is not None:
                            sink(target, phys_line_no)
                        continue
                    if isinstance(rec, dict):
                        yield target, phys_line_no, rec
                    elif sink is not None:
                        sink(target, phys_line_no)
            return
        except FileNotFoundError:
            continue
        except (EOFError, gzip.BadGzipFile, zlib.error, OSError) as exc:
            raise ReplayArchiveError(path=target, reason=f"{type(exc).__name__}: {exc}") from exc


def _iter_jsonl_records(path: Path) -> Iterator[dict[str, Any]]:
    for _, _, rec in _iter_jsonl_records_with_meta(path):
        yield rec


def _downward_grid_step_for_ask(
    ask_price: Decimal,
    price_ranges: Sequence[dict[str, str]] | None = None,
) -> Decimal:
    """Return the exact downward tick increment immediately below `ask_price` from the market's price_ranges."""
    ranges = price_ranges if price_ranges else DEFAULT_TAPERED_PRICE_RANGES
    for band in ranges:
        try:
            start = to_decimal(band["start"])
            end = to_decimal(band["end"])
            step = to_decimal(band["step"])
        except (KeyError, ValueError):
            continue
        if start < ask_price <= end:
            return step
        if ask_price == start == ZERO:
            return step
    return Decimal("0.0010")


def _normalize_reason_prefix(reason: str | None) -> str:
    if not reason:
        return "unknown"
    return str(reason).split(" (")[0].strip()


def _parse_confirmed_fee_multiplier(market_meta: dict[str, Any]) -> tuple[bool, Decimal]:
    """Require an explicit finite positive fee_multiplier on the market record; fail closed on missing/zero/invalid."""
    raw = market_meta.get("fee_multiplier")
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        return False, ONE
    try:
        dec = to_decimal(raw)
    except ValueError:
        return False, ONE
    if dec <= ZERO:
        return False, ONE
    return True, dec


class _SeriesFeeTimeline:
    """Causal per-session, KXBTC15M-only series fee_multiplier confirmation and invalidation history."""

    def __init__(self, *, raw_dir: Path, store: Any) -> None:
        # Each transition: (dt, mono_ns, ord_idx, session_id, kind, confirmed, multiplier_dec)
        # kind in ("session_start", "confirm", "invalidate", "transient_err")
        events: list[tuple[datetime, int, int, str, str, bool, Decimal]] = []
        ord_idx = 0
        self.malformed_series_records = 0

        sessions: list[dict[str, Any]] = []
        health: list[dict[str, Any]] = []
        if store is not None:
            if hasattr(store, "get_series_fee_provenance_rows"):
                sessions, health = store.get_series_fee_provenance_rows()
            elif hasattr(store, "_read_conn") and hasattr(store, "_read_lock"):
                with store._read_lock:
                    sessions = [
                        dict(r)
                        for r in store._read_conn.execute(
                            "SELECT session_id, started_at_utc FROM collector_sessions ORDER BY started_at_utc ASC"
                        ).fetchall()
                    ]
                    health = [
                        dict(r)
                        for r in store._read_conn.execute(
                            """
                            SELECT session_id, created_at_utc, event_type, details_json
                            FROM data_health_events
                            WHERE source = 'kalshi_series'
                            ORDER BY created_at_utc ASC, id ASC
                            """
                        ).fetchall()
                    ]

        for s_row in sessions:
            dt = parse_utc(s_row.get("started_at_utc"))
            sess = str(s_row.get("session_id") or "")
            if dt is not None and sess:
                ord_idx += 1
                events.append((dt, 0, ord_idx, sess, "session_start", False, ONE))

        raw_invalidation_keys: set[tuple[str, datetime]] = set()
        if raw_dir.exists():
            s_paths = _chronological_raw_paths(list(raw_dir.glob("date=*/market=_global/series_metadata.jsonl*")))
            for sp in s_paths:
                def _on_bad_series_line(_p: Path, _ln: int) -> None:
                    self.malformed_series_records += 1

                s_keys = _register_path_malformed_sink(sp, _on_bad_series_line)
                try:
                    for _, _, rec in _iter_jsonl_records_with_meta(sp):
                        dt = parse_utc(rec.get("received_at_utc"))
                        if dt is None:
                            self.malformed_series_records += 1
                            continue
                        req_obj = rec.get("request")
                        if (
                            not isinstance(req_obj, dict)
                            or "ok" not in req_obj
                            or "http_status" not in req_obj
                            or ("ok" in req_obj and type(req_obj.get("ok")) is not bool)
                            or (
                                req_obj.get("http_status") is not None
                                and type(req_obj.get("http_status")) is not int
                            )
                        ):
                            self.malformed_series_records += 1
                            continue
                        http_ok = req_obj["ok"]
                        http_status = req_obj["http_status"]
                        if http_ok is True and http_status != 200:
                            self.malformed_series_records += 1
                            continue
                        sess = str(rec.get("session_id") or "").strip()
                        if not sess:
                            continue
                        mono_raw = rec.get("monotonic_ns")
                        mono_ns = int(mono_raw) if type(mono_raw) is int and mono_raw > 0 else 0
                        ord_idx += 1
                        if not http_ok and http_status != 200:
                            events.append((dt, mono_ns, ord_idx, sess, "transient_err", False, ONE))
                            continue
                        data_obj = rec.get("data")
                        if http_ok and (
                            not isinstance(data_obj, dict)
                            or ("series" in data_obj and data_obj.get("series") is not None and not isinstance(data_obj.get("series"), dict))
                        ):
                            self.malformed_series_records += 1
                            continue
                        series_obj = (
                            data_obj.get("series")
                            if isinstance(data_obj, dict) and isinstance(data_obj.get("series"), dict)
                            else None
                        )
                        s_tkr = series_obj.get("ticker") if isinstance(series_obj, dict) else None
                        # Only an explicitly identified series can supply fee terms.
                        # A failed request can have no series body at all.
                        claims_series = isinstance(data_obj, dict) and ("series" in data_obj or "ticker" in data_obj)
                        if (http_ok or claims_series) and str(s_tkr or "").strip() != ALLOWED_SERIES:
                            continue
                        if http_ok and isinstance(data_obj, dict) and has_explicit_series_fee_multiplier(data_obj):
                            mult_str = parse_series_fee_multiplier(data_obj)
                            events.append((dt, mono_ns, ord_idx, sess, "confirm", True, to_decimal(mult_str)))
                        else:
                            raw_invalidation_keys.add((sess, dt))
                            events.append((dt, mono_ns, ord_idx, sess, "invalidate", False, ONE))
                finally:
                    _unregister_path_malformed_sink(s_keys, _on_bad_series_line)

        for h_row in health:
            dt = parse_utc(h_row.get("created_at_utc"))
            if dt is None:
                continue
            ev_type = str(h_row.get("event_type") or "")
            sess = str(h_row.get("session_id") or "").strip()
            if not sess:
                continue
            try:
                det = json.loads(h_row.get("details_json") or "{}")
            except Exception:
                det = {}
            rec_mono_raw = det.get("_recorded_monotonic_ns") if isinstance(det, dict) else None
            h_mono_ns = int(rec_mono_raw) if type(rec_mono_raw) is int and rec_mono_raw > 0 else 0
            if ev_type == "series_fee_multiplier_missing":
                if (sess, dt) in raw_invalidation_keys:
                    continue
                ord_idx += 1
                events.append((dt, h_mono_ns, ord_idx, sess, "invalidate", False, ONE))
            elif ev_type == "series_metadata_fetch_failed":
                if isinstance(det, dict) and det.get("http_status") == 200:
                    ord_idx += 1
                    events.append((dt, h_mono_ns, ord_idx, sess, "invalidate", False, ONE))
                else:
                    ord_idx += 1
                    events.append((dt, h_mono_ns, ord_idx, sess, "transient_err", False, ONE))

        events.sort(key=lambda item: (item[0], 0 if item[4] == "session_start" else 1, item[1], item[2]))
        self._events = events

    def resolve_at_full(
        self,
        dec_dt: datetime,
        market_meta: dict[str, Any],
        *,
        session_id: str = "",
        monotonic_ns: int = 0,
    ) -> tuple[bool, Decimal, bool, bool, bool]:
        """Return (confirmed, fee_multiplier, is_verified_series_provenance, has_same_utc_tie, has_unclocked_fee_transition)."""
        clean_sess = session_id.strip()
        if not clean_sess:
            mkt_ok, mkt_mult = _parse_confirmed_fee_multiplier(market_meta)
            return mkt_ok, mkt_mult, False, False, False

        causal_matched: list[tuple[int, int, str, bool, Decimal]] = []
        same_utc_tie = False
        unclocked_transition = False
        for ev_dt, ev_mono, ev_ord, ev_sess, ev_kind, ev_conf, ev_mult in self._events:
            if ev_dt > dec_dt and (ev_dt - dec_dt).total_seconds() > 30.0:
                break
            if ev_sess != clean_sess or ev_kind == "transient_err":
                continue
            if ev_dt > dec_dt:
                if ev_kind != "session_start" and ev_mono <= 0 and monotonic_ns > 0:
                    unclocked_transition = True
                if not (0 < ev_mono <= monotonic_ns):
                    continue
            if ev_mono > 0 and monotonic_ns > 0 and ev_mono > monotonic_ns:
                continue
            if ev_kind in ("confirm", "invalidate") and (ev_mono <= 0 or monotonic_ns <= 0):
                unclocked_transition = True
            if ev_dt == dec_dt and ev_kind != "session_start" and (ev_mono <= 0 or monotonic_ns <= 0):
                same_utc_tie = True
            causal_matched.append((ev_mono, ev_ord, ev_kind, ev_conf, ev_mult))

        if not causal_matched:
            mkt_ok, mkt_mult = _parse_confirmed_fee_multiplier(market_meta)
            return mkt_ok, mkt_mult, False, False, unclocked_transition

        if all(item[2] == "session_start" or item[0] > 0 for item in causal_matched):
            causal_matched.sort(key=lambda item: (0 if item[2] == "session_start" else 1, item[0], item[1]))

        confirmed = False
        cur_mult = ONE
        for _, _, ev_kind, ev_conf, ev_mult in causal_matched:
            if ev_kind == "confirm":
                confirmed = True
                cur_mult = ev_mult
            elif ev_kind in ("session_start", "invalidate"):
                confirmed = False
        return confirmed, cur_mult, True, same_utc_tie, unclocked_transition

    def resolve_at_detailed(
        self,
        dec_dt: datetime,
        market_meta: dict[str, Any],
        *,
        session_id: str = "",
        monotonic_ns: int = 0,
    ) -> tuple[bool, Decimal, bool, bool]:
        """Return (confirmed, fee_multiplier, is_verified_series_provenance, has_unresolved_same_utc_tie)."""
        conf, mult, ver_prov, same_tie, unclocked = self.resolve_at_full(
            dec_dt,
            market_meta,
            session_id=session_id,
            monotonic_ns=monotonic_ns,
        )
        return conf, mult, ver_prov, bool(same_tie or unclocked)

    def resolve_at(
        self,
        dec_dt: datetime,
        market_meta: dict[str, Any],
        *,
        session_id: str = "",
        monotonic_ns: int = 0,
    ) -> tuple[bool, Decimal, bool]:
        """Return (confirmed, fee_multiplier, is_verified_series_provenance) causally for `session_id` at `(dec_dt, monotonic_ns)`."""
        conf, mult, ver, _ = self.resolve_at_detailed(
            dec_dt,
            market_meta,
            session_id=session_id,
            monotonic_ns=monotonic_ns,
        )
        return conf, mult, ver


@dataclass(frozen=True)
class _BrtiReceiptEvent:
    recv_dt: datetime
    recv_utc: str
    session_id: str
    monotonic_ns: int
    source_ts_ms: int
    value: str
    avg_60s_value: str | None
    avg_60s_window_size: int | None
    final_15m_avg_value: str | None
    final_15m_window_size: int | None
    adapter_proc_seq: int = 0
    adapter_mono_ns: int | None = None
    eval_completed_mono_ns: int | None = None
    eval_schema_version: int | None = None
    l2_clear_gen: int | None = None
    brti_eval_decisions: dict[str, Any] | None = None
    batch_eval_boundary: bool = True
    from_sql_fallback: bool = False


_SCHEMA2_RAW_KEYS: frozenset[str] = frozenset(
    {
        "eval_schema_version",
        "eval_outcome",
        "eval_gate_mono_ns",
        "eval_fee_confirmed",
        "eval_fee_multiplier",
        "ticker_active",
        "sid_seq_rejected",
        "l2_clear_gen",
        "l2_batch_id",
        "brti_eval_decisions",
    }
)

_VALID_EVAL_OUTCOMES: frozenset[str] = frozenset(
    {
        "evaluated",
        "coalesced_skip",
        "unchanged_top_quote_skip",
        "inactive_market",
        "degraded_or_unusable_skip",
        "eval_exception",
        "sid_seq_rejected",
        "degraded_post_batch_skip",
        "inactive_ticker",
        "not_scheduled",
        "batch_interrupted",
    }
)


@dataclass(slots=True)
class _AdapterRun:
    """Endpoints of a contiguous run of validated adapter sequence numbers."""

    lo: int
    hi: int
    first: tuple[int, int, int]  # writer clock, adapter clock, L2 batch (zero when absent)
    last: tuple[int, int, int]

    def extend(self, right: _AdapterRun) -> None:
        self.hi = right.hi
        self.first = tuple(a or b for a, b in zip(self.first, right.first))
        self.last = tuple(b or a for a, b in zip(self.last, right.last))


def _track_adapter_order(
    counters: dict[str, Any] | None,
    path: Path,
    line: int,
    session: str,
    seq: int,
    mono: int,
    adapter: int | None,
    batch: int | None = None,
) -> None:
    """Validate both neighbors, even when a whole stream is read ahead of the others.

    Collapse adjacent IDs so memory follows unresolved gaps, not the number of ticks.
    An L2 partition can also be read by the sibling index. Count each line only once.
    """
    if counters is None or not session or seq <= 0:
        return
    sources = counters.setdefault("_adapter_sources", {})
    key = (path, session)
    prev_line, prev_seq = sources.get(key, (0, 0))
    if line <= prev_line:
        return
    sources[key] = line, seq
    runs: list[_AdapterRun] = counters.setdefault("_adapter_runs", {}).setdefault(session, [])
    i = bisect.bisect_right(runs, seq, key=lambda run: run.lo)
    left = runs[i - 1] if i else None
    right = runs[i] if i < len(runs) else None
    duplicate = left is not None and seq <= left.hi
    if duplicate or seq <= prev_seq:
        counters["invalid_or_missing_raw_clocks"] = counters.get("invalid_or_missing_raw_clocks", 0) + 1
        if duplicate:
            return
    clocks = (mono, adapter or 0, batch or 0)
    for j, value in enumerate(clocks):
        if value and ((left and left.last[j] > value) or (right and 0 < right.first[j] < value)):
            reason = "contradictory_eval_schedule_metadata" if j == 2 else "invalid_or_missing_raw_clocks"
            counters[reason] = counters.get(reason, 0) + 1
    current = _AdapterRun(seq, seq, clocks, clocks)
    if right and seq + 1 == right.lo:
        current.extend(right)
        runs.pop(i)
    if left and left.hi + 1 == seq:
        left.extend(current)
    else:
        runs.insert(i, current)


def _check_sparse_adapter_runs(counters: dict[str, Any]) -> None:
    # A gap in an archive is not itself an inversion. Carry each available
    # bound past runs without that field, e.g. controls between L2 batches.
    for runs in counters.get("_adapter_runs", {}).values():
        bounds = [0, 0, 0]
        for run in runs:
            for j, first in enumerate(run.first):
                if first and first < bounds[j]:
                    reason = "contradictory_eval_schedule_metadata" if j == 2 else "invalid_or_missing_raw_clocks"
                    counters[reason] += 1
                bounds[j] = run.last[j] or bounds[j]


def _validate_brti_decisions(
    decisions: dict[str, Any] | None,
    boundary: Any,
    adapter: int | None,
    completed: int | None,
) -> bool:
    if decisions is None or type(boundary) is not bool:
        return False
    if not boundary:
        return not decisions and completed is None
    for ticker, decision in decisions.items():
        if not ticker.strip() or not isinstance(decision, dict):
            return False
        outcome = decision.get("outcome")
        gate = decision.get("gate_ns")
        done = decision.get("completed_ns")
        if (
            not isinstance(outcome, str)
            or outcome not in _VALID_EVAL_OUTCOMES
            or outcome in ("sid_seq_rejected", "batch_interrupted")
            or type(gate) is not int
            or type(done) is not int
            or adapter is None
            or completed is None
            or not adapter <= gate <= done <= completed
        ):
            return False
    return True


def _track_proc_seq_clock_monotonicity(
    diag_counters: dict[str, Any],
    *,
    bucket_key: tuple[str, str],
    proc_seq: int,
    mono_ns: int,
    ad_mono: int | None = None,
    egate_mono: int | None = None,
    edone_mono: int | None = None,
) -> None:
    """Verify O(1)-memory non-decreasing clocks across distinct adapter_proc_seq IDs, tagging each bound with its own proc_seq."""
    if proc_seq <= 0:
        return
    table: dict[tuple[str, str], dict[str, tuple[int, int]]] = diag_counters.setdefault("_proc_clock_bounds", {})
    slot = table.setdefault(bucket_key, {})

    def _check_and_update(field: str, val: int | None, *, also_after_field: str | None = None) -> None:
        if val is None or val <= 0:
            return
        prev_pair = slot.get(field)
        if prev_pair is not None:
            p_ps, p_val = prev_pair
            if (proc_seq > p_ps and val < p_val) or (proc_seq < p_ps and val > p_val):
                diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
        if also_after_field is not None:
            other_pair = slot.get(also_after_field)
            if other_pair is not None:
                o_ps, o_val = other_pair
                if proc_seq > o_ps and val < o_val:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
        if prev_pair is None or proc_seq >= prev_pair[0]:
            slot[field] = (proc_seq, val if prev_pair is None else max(val, prev_pair[1]))

    _check_and_update("mono", mono_ns if mono_ns > 0 else None)
    _check_and_update("ad_mono", ad_mono)
    _check_and_update("egate", egate_mono, also_after_field="edone")
    _check_and_update("edone", edone_mono)


def _iter_sorted_single_brti_file(
    path: Path,
    *,
    file_ord: int,
    min_dt: datetime,
    max_dt: datetime,
    diag_counters: dict[str, Any],
    lookahead: int = 256,
) -> Iterator[tuple[tuple[datetime, int, int], _BrtiReceiptEvent]]:
    """Yield one raw BRTI file's valid frames in monotonic receipt order, isolating any malformed frames."""
    heap: list[tuple[tuple[datetime, int, int], _BrtiReceiptEvent]] = []
    last_emitted_dt: datetime | None = None
    line_idx = 0

    def _on_bad_brti_line(bad_p: Path, phys_ln: int) -> None:
        _record_unique_damaged_line(diag_counters, "malformed_brti_frames", bad_p, phys_ln)

    b_keys = _register_path_malformed_sink(path, _on_bad_brti_line)
    try:
        for src_p, phys_ln, rec in _iter_jsonl_records_with_meta(path):
            recv_utc = str(rec.get("received_at_utc") or "")
            recv_dt = parse_utc(recv_utc)
            if recv_dt is None:
                _record_unique_damaged_line(diag_counters, "malformed_brti_frames", src_p, phys_ln)
                continue
            if recv_dt < min_dt or recv_dt > max_dt:
                continue
            ws_msg = rec.get("ws_message")
            if (
                not isinstance(ws_msg, dict)
                or ws_msg.get("type") != "cfbenchmarks_value"
                or not isinstance(ws_msg.get("msg"), dict)
            ):
                _record_unique_damaged_line(diag_counters, "malformed_brti_frames", src_p, phys_ln)
                continue
            try:
                parsed = parse_cfbenchmarks_value_message(ws_msg, received_at_utc=recv_utc)
            except Exception:
                _record_unique_damaged_line(diag_counters, "malformed_brti_frames", src_p, phys_ln)
                continue
            if not parsed.get("source_ts_valid") or parsed.get("source_ts_ms") is None:
                _record_unique_damaged_line(diag_counters, "malformed_brti_frames", src_p, phys_ln)
                continue
            src_ms = int(parsed["source_ts_ms"])
            sess = str(rec.get("session_id") or "")
            mono_raw = rec.get("monotonic_ns")
            if type(mono_raw) is int and mono_raw > 0:
                mono_ns = int(mono_raw)
            else:
                mono_ns = 0
                diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            pseq_raw = rec.get("adapter_proc_seq")
            proc_seq = int(pseq_raw) if type(pseq_raw) is int and pseq_raw > 0 else 0
            if "adapter_proc_seq" in rec and pseq_raw is not None and (type(pseq_raw) is not int or pseq_raw <= 0):
                diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            amono_raw = rec.get("adapter_mono_ns")
            if type(amono_raw) is int and amono_raw > 0:
                ad_mono = int(amono_raw)
            else:
                ad_mono = None
                if "adapter_mono_ns" in rec and amono_raw is not None:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            edone_raw = rec.get("eval_completed_mono_ns")
            if type(edone_raw) is int and edone_raw > 0 and (ad_mono is None or edone_raw >= ad_mono):
                edone_mono = int(edone_raw)
            else:
                edone_mono = None
                if "eval_completed_mono_ns" in rec and edone_raw is not None:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            has_s2_key = any(k in rec for k in _SCHEMA2_RAW_KEYS)
            eschema_raw = rec.get("eval_schema_version")
            if has_s2_key:
                if sess:
                    diag_counters.setdefault("_schema2_sessions", set()).add(sess)
                if eschema_raw is None:
                    eschema_ver = None
                    diag_counters["incomplete_eval_schedule_metadata"] = (
                        int(diag_counters.get("incomplete_eval_schedule_metadata", 0)) + 1
                    )
                elif type(eschema_raw) is not int or eschema_raw != 2:
                    eschema_ver = None
                    diag_counters["malformed_eval_schedule_metadata"] = (
                        int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                    )
                else:
                    eschema_ver = 2
                    if proc_seq <= 0 or ad_mono is None:
                        diag_counters["invalid_or_missing_raw_clocks"] = (
                            int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
                        )
            else:
                eschema_ver = None
                if sess:
                    non_s2 = diag_counters.setdefault("_non_schema2_counts", {})
                    non_s2[sess] = int(non_s2.get(sess, 0)) + 1
            cgen_raw = rec.get("l2_clear_gen")
            cgen_val = int(cgen_raw) if type(cgen_raw) is int and cgen_raw >= 0 else None
            if (eschema_ver == 2 or cgen_raw is not None) and cgen_val is None:
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )
            bdecs_raw = rec.get("brti_eval_decisions")
            if bdecs_raw is None:
                bdecs_val = None
            elif isinstance(bdecs_raw, dict):
                bdecs_val = bdecs_raw
            else:
                bdecs_val = None
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )
            if eschema_ver == 2 and not _validate_brti_decisions(
                bdecs_val, rec.get("batch_eval_boundary", True), ad_mono, edone_mono
            ):
                diag_counters["contradictory_eval_schedule_metadata"] = (
                    diag_counters.get("contradictory_eval_schedule_metadata", 0) + 1
                )
            _track_adapter_order(diag_counters, src_p, phys_ln, sess, proc_seq, mono_ns, ad_mono)
            line_idx += 1
            sort_key = (recv_dt, file_ord, line_idx)
            ev = _BrtiReceiptEvent(
                recv_dt=recv_dt,
                recv_utc=recv_utc,
                session_id=sess,
                monotonic_ns=mono_ns,
                source_ts_ms=src_ms,
                value=str(parsed["value"]),
                avg_60s_value=parsed.get("avg_60s_value"),
                avg_60s_window_size=parsed.get("avg_60s_window_size"),
                final_15m_avg_value=parsed.get("final_15m_avg_value"),
                final_15m_window_size=parsed.get("final_15m_window_size"),
                adapter_proc_seq=proc_seq,
                adapter_mono_ns=ad_mono,
                eval_completed_mono_ns=edone_mono,
                eval_schema_version=eschema_ver,
                l2_clear_gen=cgen_val,
                brti_eval_decisions=bdecs_val,
                batch_eval_boundary=rec.get("batch_eval_boundary") is not False,
                from_sql_fallback=False,
            )
            if last_emitted_dt is not None and recv_dt < last_emitted_dt:
                diag_counters["backward_raw_brti_records"] += 1
                continue
            heapq.heappush(heap, (sort_key, ev))
            if len(heap) >= lookahead:
                item = heapq.heappop(heap)
                last_emitted_dt = item[0][0]
                yield item
    finally:
        _unregister_path_malformed_sink(b_keys, _on_bad_brti_line)

    while heap:
        item = heapq.heappop(heap)
        last_emitted_dt = item[0][0]
        yield item


def _iter_raw_brti_partitions_merged(
    raw_dir: Path,
    *,
    min_dt: datetime,
    max_dt: datetime,
    diag_counters: dict[str, int],
) -> Iterator[tuple[tuple[datetime, int, int], _BrtiReceiptEvent]]:
    """Lazy 2-file sliding priority-queue merge over BRTI files: <=2 open streams, <1 MiB retained, exact same-day .gz/.jsonl & cross-midnight order."""
    if not raw_dir.exists():
        return
    min_date_part = (min_dt - timedelta(days=1)).strftime("date=%Y-%m-%d")
    max_date_part = (max_dt + timedelta(days=1)).strftime("date=%Y-%m-%d")
    date_names = sorted(
        entry.name
        for entry in os.scandir(raw_dir)
        if entry.is_dir() and min_date_part <= entry.name <= max_date_part
    )
    if not date_names:
        return

    def _lazy_brti_paths() -> Iterator[tuple[int, Path]]:
        f_idx = 0
        for d_name in date_names:
            g_dir = raw_dir / d_name / "market=_global"
            if not g_dir.is_dir():
                continue
            day_files = _chronological_raw_paths(
                [p for p in g_dir.iterdir() if p.name.startswith("brti_ws.jsonl")]
            )
            for p in day_files:
                yield f_idx, p
                f_idx += 1

    path_gen = _lazy_brti_paths()
    active_heap: list[tuple[tuple[datetime, int, int], int, _BrtiReceiptEvent, Iterator[tuple[tuple[datetime, int, int], _BrtiReceiptEvent]]]] = []

    def _activate_next_file() -> None:
        for f_ord, f_path in path_gen:
            it = _iter_sorted_single_brti_file(
                f_path,
                file_ord=f_ord,
                min_dt=min_dt,
                max_dt=max_dt,
                diag_counters=diag_counters,
            )
            first_item = next(it, None)
            if first_item is not None:
                heapq.heappush(active_heap, (first_item[0], f_ord, first_item[1], it))
                return

    # 2 active file streams merge same-day (.jsonl.gz + .jsonl) AND cross-midnight overlaps with <=2 open descriptors
    _activate_next_file()
    _activate_next_file()
    last_merged_dt: datetime | None = None
    while active_heap:
        sk, f_ord, ev, it = heapq.heappop(active_heap)
        if last_merged_dt is not None and sk[0] < last_merged_dt:
            diag_counters["backward_raw_brti_records"] += 1
        else:
            last_merged_dt = sk[0]
        yield (sk, ev)
        nxt_item = next(it, None)
        if nxt_item is not None:
            heapq.heappush(active_heap, (nxt_item[0], f_ord, nxt_item[1], it))
        else:
            _activate_next_file()


def _stored_brti_tick(row: dict[str, Any]) -> _BrtiReceiptEvent | None:
    parsed = validated_brti_observation(row)
    if parsed is None:
        return None
    recv = parsed["received_at_utc"]
    recv_dt = parse_utc(recv)
    if recv_dt is None:
        return None
    return _BrtiReceiptEvent(
        recv_dt=recv_dt, recv_utc=recv, session_id="", monotonic_ns=0,
        source_ts_ms=parsed["source_ts_ms"], value=parsed["value"],
        avg_60s_value=parsed["avg_60s_value"], avg_60s_window_size=parsed["avg_60s_window_size"],
        final_15m_avg_value=parsed["final_15m_avg_value"], final_15m_window_size=parsed["final_15m_window_size"],
        from_sql_fallback=True,
    )


def _startup_brti_ticks(store: Any, as_of: datetime) -> dict[int, _BrtiReceiptEvent]:
    """Reconstruct the adapter's last 2,400 rows using only receipts available at startup."""
    conn = getattr(store, "_read_conn", None) or getattr(store, "_conn", None)
    if conn is None:
        rows = store.get_recent_brti_observations(limit=2400) if hasattr(store, "get_recent_brti_observations") else []
    else:
        cutoff = int(as_of.timestamp() * 1000)
        with getattr(store, "_read_lock", contextlib.nullcontext()):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brti_observations'").fetchone():
                return {}
            rows = conn.execute(
                """SELECT index_id, channel, source_ts_ms, received_at_utc, value, avg_60s_value, raw_json
                   FROM brti_observations
                   WHERE source_ts_ms BETWEEN ? AND ? AND julianday(received_at_utc) <= julianday(?)
                   ORDER BY source_ts_ms DESC LIMIT 2400""",
                (cutoff - 2_430_000, cutoff + 30_000, utc_iso(as_of)),
            ).fetchall()
    return {tick.source_ts_ms: tick for row in rows if (tick := _stored_brti_tick(dict(row))) and tick.recv_dt <= as_of}


def _iter_sqlite_brti_fallback_paginated(
    store: Any,
    *,
    min_dt: datetime,
    max_dt: datetime,
    diag_counters: dict[str, int],
) -> Iterator[tuple[tuple[datetime, int, int], _BrtiReceiptEvent]]:
    """Stream SQLite brti_observations in 1,000-row pages identically for ReadOnlyReplayStore and OperationalStore."""
    start_s = utc_iso(min_dt)
    end_s = utc_iso(max_dt)
    row_iter: Iterator[dict[str, Any]]
    if hasattr(store, "iter_brti_observations_paginated"):
        row_iter = store.iter_brti_observations_paginated(start_s, end_s, page_size=1000)
    elif hasattr(store, "_read_conn") and hasattr(store, "_read_lock"):
        row_iter = _paginate_brti_sql_connection(store._read_conn, store._read_lock, start_s, end_s, page_size=1000)
    elif hasattr(store, "iter_brti_observations_between"):
        row_iter = iter(store.iter_brti_observations_between(start_s, end_s))
    else:
        return

    for idx, row in enumerate(row_iter, 1):
        tick = _stored_brti_tick(row)
        if tick is not None and min_dt <= tick.recv_dt <= max_dt:
            yield (tick.recv_dt, 999_999, idx), tick


def _iter_merged_brti_stream(
    *,
    raw_dir: Path,
    store: Any,
    ranker: Any = None,
    min_dt: datetime,
    max_dt: datetime,
    diag_counters: dict[str, int],
) -> Iterator[_BrtiReceiptEvent]:
    """Merge raw BRTI stream + paginated SQLite stream by receipt order (resolving exact-UTC ties) before deduplication."""
    streams = [
        _iter_raw_brti_partitions_merged(
            raw_dir,
            min_dt=min_dt,
            max_dt=max_dt,
            diag_counters=diag_counters,
        )
    ]
    if store is not None:
        streams.append(
            _iter_sqlite_brti_fallback_paginated(
                store,
                min_dt=min_dt,
                max_dt=max_dt,
                diag_counters=diag_counters,
            )
        )

    seen_source_ms: set[int] = set()
    seen_queue: deque[int] = deque()
    merged_it = heapq.merge(*streams, key=lambda item: item[0])
    pending_first = next(merged_it, None)
    while pending_first is not None:
        cur_dt = pending_first[0][0]
        group = [pending_first]
        pending_first = next(merged_it, None)
        while pending_first is not None and pending_first[0][0] == cur_dt:
            group.append(pending_first)
            pending_first = next(merged_it, None)
        if len(group) > 1:
            tie_in = [
                ("brti", g[1].session_id, g[1].monotonic_ns, g[0][1], g[0][2], g[1])
                for g in group
            ]
            ordered_evs = [payload for _, payload in _resolve_tie_group_order(tie_in)]
        else:
            ordered_evs = [group[0][1]]
        for ev in ordered_evs:
            if ev.source_ts_ms in seen_source_ms:
                continue
            seen_source_ms.add(ev.source_ts_ms)
            seen_queue.append(ev.source_ts_ms)
            if len(seen_queue) > 10_000:
                seen_source_ms.discard(seen_queue.popleft())
            if ev.from_sql_fallback:
                diag_counters["brti_sql_fallback_rows"] = int(diag_counters.get("brti_sql_fallback_rows", 0)) + 1
            diag_counters["brti_receipts_loaded"] += 1
            yield ev


def _max_valid_ob_dt_in_file(path: Path) -> datetime | None:
    """Lazily inspect the maximum valid orderbook receipt UTC in a preceding partition when a continuation begins with damage."""
    best: datetime | None = None
    for _, _, rec in _iter_jsonl_records_with_meta(path):
        dt = parse_utc(rec.get("received_at_utc"))
        ws_m = rec.get("ws_message")
        if dt is not None and isinstance(ws_m, dict) and ws_m.get("type") in ("orderbook_snapshot", "orderbook_delta"):
            if best is None or dt > best:
                best = dt
    return best


def _iter_sorted_single_ob_file(
    path: Path,
    *,
    file_ord: int,
    diag_counters: dict[str, Any],
    prev_file_paths: Sequence[Path] = (),
    lookahead: int = 4096,
) -> Iterator[Any]:
    """Yield one raw orderbook_ws file in monotonic receipt_dt order while preserving causal barriers on damaged lines."""
    heap: list[Any] = []
    last_emitted_dt: datetime | None = None
    max_seen_dt: datetime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    saw_valid_dt_in_file = False
    resolved_prev_floor = False
    line_idx = 0
    pending_malformed = 0

    def _on_bad_ob_line(bad_p: Path, phys_ln: int) -> None:
        nonlocal pending_malformed
        _record_unique_damaged_line(diag_counters, "malformed_ob_frames", bad_p, phys_ln)
        pending_malformed += 1

    def _push_malformed_marker() -> None:
        nonlocal line_idx, max_seen_dt, resolved_prev_floor
        if not saw_valid_dt_in_file and not resolved_prev_floor:
            resolved_prev_floor = True
            for prev_p in reversed(prev_file_paths):
                prev_max = _max_valid_ob_dt_in_file(prev_p)
                if prev_max is not None:
                    if prev_max > max_seen_dt:
                        max_seen_dt = prev_max
                    break
        line_idx += 1
        bad_dt = max_seen_dt
        heapq.heappush(
            heap,
            (
                (bad_dt, file_ord, line_idx),
                bad_dt,
                utc_iso(bad_dt),
                "",
                0,
                {"type": "_malformed_raw_line"},
                None,
                0,
                None,
                None,
                False,
                {},
            ),
        )

    ob_keys = _register_path_malformed_sink(path, _on_bad_ob_line)
    try:
        for src_p, phys_ln, rec in _iter_jsonl_records_with_meta(path):
            while pending_malformed > 0:
                pending_malformed -= 1
                _push_malformed_marker()
            recv_utc = str(rec.get("received_at_utc") or "")
            recv_dt = parse_utc(recv_utc)
            ws_msg = rec.get("ws_message")
            if recv_dt is None or not isinstance(ws_msg, dict):
                _record_unique_damaged_line(diag_counters, "malformed_ob_frames", src_p, phys_ln)
                _push_malformed_marker()
                continue
            saw_valid_dt_in_file = True
            if recv_dt > max_seen_dt:
                max_seen_dt = recv_dt
            m_type = str(ws_msg.get("type") or "")
            if m_type not in ("orderbook_snapshot", "orderbook_delta") or not isinstance(ws_msg.get("msg"), dict):
                _record_unique_damaged_line(diag_counters, "malformed_ob_frames", src_p, phys_ln)
                _push_malformed_marker()
                continue
            sess = str(rec.get("session_id") or "")
            mono_raw = rec.get("monotonic_ns")
            if type(mono_raw) is int and mono_raw > 0:
                mono_ns = int(mono_raw)
            else:
                mono_ns = 0
                diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            raw_bnd = rec.get("batch_eval_boundary")
            batch_bnd = raw_bnd if isinstance(raw_bnd, bool) else None
            pseq_raw = rec.get("adapter_proc_seq")
            proc_seq = int(pseq_raw) if type(pseq_raw) is int and pseq_raw > 0 else 0
            if "adapter_proc_seq" in rec and pseq_raw is not None and (type(pseq_raw) is not int or pseq_raw <= 0):
                diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            amono_raw = rec.get("adapter_mono_ns")
            if type(amono_raw) is int and amono_raw > 0:
                ad_mono = int(amono_raw)
            else:
                ad_mono = None
                if "adapter_mono_ns" in rec and amono_raw is not None:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            egate_raw = rec.get("eval_gate_mono_ns")
            if type(egate_raw) is int and egate_raw > 0 and (ad_mono is None or egate_raw >= ad_mono):
                egate_mono = int(egate_raw)
            else:
                egate_mono = None
                if "eval_gate_mono_ns" in rec and egate_raw is not None:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            edone_raw = rec.get("eval_completed_mono_ns")
            min_done_ref = egate_mono if egate_mono is not None else ad_mono
            if type(edone_raw) is int and edone_raw > 0 and (min_done_ref is None or edone_raw >= min_done_ref):
                edone_mono = int(edone_raw)
            else:
                edone_mono = None
                if "eval_completed_mono_ns" in rec and edone_raw is not None:
                    diag_counters["invalid_or_missing_raw_clocks"] = int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
            post_deg_raw = rec.get("batch_post_degraded")
            if post_deg_raw is not None and type(post_deg_raw) is not bool:
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )
            post_deg = bool(post_deg_raw is True)
            has_s2_key = any(k in rec for k in _SCHEMA2_RAW_KEYS)
            eschema_raw = rec.get("eval_schema_version")
            if has_s2_key:
                if sess:
                    diag_counters.setdefault("_schema2_sessions", set()).add(sess)
                if eschema_raw is None:
                    eschema_ver = None
                    diag_counters["incomplete_eval_schedule_metadata"] = (
                        int(diag_counters.get("incomplete_eval_schedule_metadata", 0)) + 1
                    )
                elif type(eschema_raw) is not int or eschema_raw != 2:
                    eschema_ver = None
                    diag_counters["malformed_eval_schedule_metadata"] = (
                        int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                    )
                else:
                    eschema_ver = 2
                    if proc_seq <= 0 or ad_mono is None:
                        diag_counters["invalid_or_missing_raw_clocks"] = (
                            int(diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
                        )
            else:
                eschema_ver = None
                if sess:
                    non_s2 = diag_counters.setdefault("_non_schema2_counts", {})
                    non_s2[sess] = int(non_s2.get(sess, 0)) + 1

            eoutcome_raw = rec.get("eval_outcome")
            if eoutcome_raw is None:
                eoutcome = None
            elif type(eoutcome_raw) is str and eoutcome_raw in _VALID_EVAL_OUTCOMES:
                eoutcome = eoutcome_raw
            else:
                eoutcome = None
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )

            tkr_act_raw = rec.get("ticker_active")
            if tkr_act_raw is None:
                tkr_act = None
                if eschema_ver == 2:
                    diag_counters["incomplete_eval_schedule_metadata"] = (
                        int(diag_counters.get("incomplete_eval_schedule_metadata", 0)) + 1
                    )
            elif type(tkr_act_raw) is bool:
                tkr_act = tkr_act_raw
            else:
                tkr_act = None
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )

            sid_rej_raw = rec.get("sid_seq_rejected")
            if sid_rej_raw is not None and type(sid_rej_raw) is not bool:
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )
            sid_rej = bool(sid_rej_raw is True)

            efee_conf_raw = rec.get("eval_fee_confirmed")
            if efee_conf_raw is None:
                efee_conf = None
            elif type(efee_conf_raw) is bool:
                efee_conf = efee_conf_raw
            else:
                efee_conf = None
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )

            efee_mult_raw = rec.get("eval_fee_multiplier")
            efee_mult_malformed = False
            if efee_mult_raw is None:
                efee_mult = None
            elif type(efee_mult_raw) is str:
                try:
                    m_dec = to_decimal(efee_mult_raw)
                    if not m_dec.is_finite() or m_dec <= ZERO:
                        raise ValueError("non-positive eval_fee_multiplier")
                    efee_mult = efee_mult_raw
                except (ArithmeticError, TypeError, ValueError):
                    efee_mult = None
                    efee_mult_malformed = True
                    diag_counters["malformed_eval_schedule_metadata"] = (
                        int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                    )
            else:
                efee_mult = None
                efee_mult_malformed = True
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )

            cgen_raw = rec.get("l2_clear_gen")
            cgen_val = int(cgen_raw) if type(cgen_raw) is int and cgen_raw >= 0 else None
            if (eschema_ver == 2 or cgen_raw is not None) and cgen_val is None:
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )
            bid_raw = rec.get("l2_batch_id")
            bid_val = int(bid_raw) if type(bid_raw) is int and bid_raw >= 1 else None
            if (eschema_ver == 2 or bid_raw is not None) and bid_val is None:
                diag_counters["malformed_eval_schedule_metadata"] = (
                    int(diag_counters.get("malformed_eval_schedule_metadata", 0)) + 1
                )

            if sess and proc_seq > 0:
                _track_proc_seq_clock_monotonicity(
                    diag_counters,
                    bucket_key=(sess, f"ob:{ws_msg['msg'].get('market_ticker') or path.parent.name}"),
                    proc_seq=proc_seq,
                    mono_ns=mono_ns,
                    ad_mono=ad_mono,
                    egate_mono=egate_mono,
                    edone_mono=edone_mono,
                )
                _track_adapter_order(diag_counters, src_p, phys_ln, sess, proc_seq, mono_ns, ad_mono, bid_val)

            extra_meta = {
                "src_path": src_p,
                "phys_line": phys_ln,
                "eval_gate_mono_ns": egate_mono,
                "eval_schema_version": eschema_ver,
                "eval_outcome": eoutcome,
                "ticker_active": tkr_act,
                "sid_seq_rejected": sid_rej,
                "eval_fee_confirmed": efee_conf,
                "eval_fee_multiplier": efee_mult,
                "eval_fee_multiplier_malformed": efee_mult_malformed,
                "l2_clear_gen": cgen_val,
                "l2_batch_id": bid_val,
            }
            line_idx += 1
            sort_key = (recv_dt, file_ord, line_idx)
            if last_emitted_dt is not None and recv_dt < last_emitted_dt:
                diag_counters["backward_raw_ob_records"] += 1
                yield (
                    (last_emitted_dt, file_ord, line_idx),
                    recv_dt,
                    recv_utc,
                    sess,
                    mono_ns,
                    ws_msg,
                    True,
                    batch_bnd,
                    proc_seq,
                    ad_mono,
                    edone_mono,
                    post_deg,
                    extra_meta,
                )
                continue
            heapq.heappush(
                heap,
                (sort_key, recv_dt, recv_utc, sess, mono_ns, ws_msg, batch_bnd, proc_seq, ad_mono, edone_mono, post_deg, extra_meta),
            )
            if len(heap) >= lookahead:
                sk, dt_o, utc_o, sess_o, mono_o, msg_o, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o = heapq.heappop(heap)
                last_emitted_dt = sk[0]
                yield (sk, dt_o, utc_o, sess_o, mono_o, msg_o, False, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o)

        while pending_malformed > 0:
            pending_malformed -= 1
            _push_malformed_marker()
    finally:
        _unregister_path_malformed_sink(ob_keys, _on_bad_ob_line)

    while heap:
        sk, dt_o, utc_o, sess_o, mono_o, msg_o, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o = heapq.heappop(heap)
        last_emitted_dt = sk[0]
        yield (sk, dt_o, utc_o, sess_o, mono_o, msg_o, False, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o)


def _iter_ordered_market_ob_events(
    raw_dir_or_paths: Path | Sequence[Path],
    ticker: str | None = None,
    *,
    ranker: Any = None,
    diag_counters: dict[str, Any] | None = None,
    include_batch_boundary: bool = False,
    include_adapter_meta: bool = False,
) -> Iterator[Any]:
    """K-way merge all raw orderbook_ws files in true receipt order, resolving same-timestamp ties topologically."""
    counters: dict[str, Any] = diag_counters if diag_counters is not None else {"backward_raw_ob_records": 0}
    if isinstance(raw_dir_or_paths, Path):
        assert ticker is not None
        safe = _safe_segment(ticker)
        raw_paths = (
            [
                p
                for p in raw_dir_or_paths.glob(f"date=*/market={safe}/orderbook_ws.jsonl*")
                if p.name.endswith((".jsonl", ".jsonl.gz"))
            ]
            if raw_dir_or_paths.exists()
            else []
        )
    else:
        raw_paths = list(raw_dir_or_paths)

    ordered_paths = _chronological_raw_paths(raw_paths)
    streams = [
        _iter_sorted_single_ob_file(
            p,
            file_ord=f_idx,
            diag_counters=counters,
            prev_file_paths=tuple(ordered_paths[:f_idx]),
        )
        for f_idx, p in enumerate(ordered_paths)
    ]
    seen_exact_receipts: set[tuple[str, str, int, int, str]] = set()
    seen_queue: deque[tuple[str, str, int, int, str]] = deque()

    merged_it = heapq.merge(*streams, key=lambda item: item[0])
    pending = next(merged_it, None)
    while pending is not None:
        cur_dt = pending[0][0]
        group = [pending]
        pending = next(merged_it, None)
        while pending is not None and pending[0][0] == cur_dt:
            group.append(pending)
            pending = next(merged_it, None)
        if len(group) > 1:
            use_pseq = all(g[8] > 0 for g in group)
            tie_in = [
                ("ob", g[3], g[8] if use_pseq else g[4], g[0][1], g[0][2], g)
                for g in group
            ]
            ordered_group = [payload for _, payload in _resolve_tie_group_order(tie_in)]
        else:
            ordered_group = group

        for _, dt_o, utc_o, sess_o, mono_o, msg_o, backward_flag, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o in ordered_group:
            if msg_o.get("type") != "_malformed_raw_line":
                canon_msg = json.dumps(msg_o, sort_keys=True, separators=(",", ":"))
                exact_key = (sess_o, utc_o, mono_o, pseq_o, canon_msg)
                if exact_key in seen_exact_receipts:
                    continue
                seen_exact_receipts.add(exact_key)
                seen_queue.append(exact_key)
                if len(seen_queue) > 4096:
                    seen_exact_receipts.discard(seen_queue.popleft())
            if include_adapter_meta:
                yield dt_o, utc_o, sess_o, mono_o, msg_o, backward_flag, bnd_o, pseq_o, amono_o, edone_o, pdeg_o, xmeta_o
            elif include_batch_boundary:
                yield dt_o, utc_o, sess_o, mono_o, msg_o, backward_flag, bnd_o
            else:
                yield dt_o, utc_o, sess_o, mono_o, msg_o, backward_flag


def _is_valid_sibling_l2_frame(ws_m: dict[str, Any], part_ticker: str, recv_utc: str) -> bool:
    """Verify a sibling orderbook_ws record is structurally valid, in its own partition, and passes price/numeric bounds."""
    m_type = str(ws_m.get("type") or "")
    if m_type not in ("orderbook_snapshot", "orderbook_delta"):
        return False
    r_sid = ws_m.get("sid")
    r_seq = ws_m.get("seq")
    m_body = ws_m.get("msg")
    if type(r_sid) is not int or r_sid < 1 or type(r_seq) is not int or r_seq < 1 or not isinstance(m_body, dict):
        return False
    m_tkr = str(m_body.get("market_ticker") or "")
    if m_tkr != part_ticker or not is_valid_kxbtc15m_ticker(m_tkr):
        return False
    if not _validate_ws_frame_numerics(ws_m, m_body, m_type):
        return False
    if m_type == "orderbook_snapshot":
        tb = OrderBookState(ticker=m_tkr)
        try:
            tb.apply_ws_snapshot(m_body, seq=r_seq, received_at_utc=recv_utc, envelope=ws_m)
        except (ArithmeticError, KeyError, TypeError, ValueError, OSError):
            return False
        return tb.invalid_levels_count == 0
    side_s = str(m_body.get("side") or "")
    if side_s not in ("yes", "no"):
        return False
    try:
        p_dec = to_decimal(m_body["price_dollars"])
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False
    if not (ZERO < p_dec < ONE) or p_dec.as_tuple().exponent < -4:
        return False
    return True


class _SubscriptionSeqIndex:
    """Bounded cross-ticker subscription sequence verifier for overlapping KXBTC15M rotation windows."""

    def __init__(self, raw_dir: Path, *, diag_counters: dict[str, Any] | None = None) -> None:
        self._raw_dir = raw_dir
        self._diag_counters = diag_counters
        self._active_window_keys: tuple[str, ...] = ()
        self._controls_loaded_dates: set[str] = set()
        self._market_dirs: dict[str, dict[str, Path]] = {}
        self._pending_dirs: dict[str, dict[str, Path]] = {}
        self._loaded_market_partitions: dict[str, set[str]] = {}
        # (date_key, session_id, sid, seq) -> list[(recv_dt, mono_ns, proc_seq, market_ticker, is_valid, msg_type)]
        self._seq_map: dict[tuple[str, str, int, int], list[tuple[datetime, int, int, str, bool, str]]] = {}
        # (date_key, session_id, sid, part_ticker) -> sorted list[(recv_dt, mono_ns, proc_seq, seq, market_ticker, is_valid, msg_type)]
        self._stream_events: dict[tuple[str, str, int, str], list[tuple[datetime, int, int, int, str, bool, str]]] = {}
        self._stream_event_dts: dict[tuple[str, str, int, str], list[datetime]] = {}
        self._stream_event_pseqs: dict[tuple[str, str, int, str], list[int]] = {}
        self._stream_pseq_sorted: dict[tuple[str, str, int, str], bool] = {}
        self._stream_keys_by_sid: dict[tuple[str, str, int], list[tuple[str, str, int, str]]] = {}
        self._disconnect_events: dict[tuple[str, str], list[tuple[datetime, int, int, int | None]]] = {}
        self._disconnect_by_proc: dict[tuple[str, str], list[tuple[datetime, int, int, int | None]]] = {}
        self._disconnect_legacy: dict[tuple[str, str], list[tuple[datetime, int, int, int | None]]] = {}

    def _evict_outside_dates(self, keep_set: set[str]) -> None:
        for k_seq in [k for k in self._seq_map if k[0] not in keep_set]:
            self._seq_map.pop(k_seq, None)
        for k_st in [k for k in self._stream_events if k[0] not in keep_set]:
            self._stream_events.pop(k_st, None)
            self._stream_event_dts.pop(k_st, None)
            self._stream_event_pseqs.pop(k_st, None)
            self._stream_pseq_sorted.pop(k_st, None)
        for k_sid in [k for k in self._stream_keys_by_sid if k[0] not in keep_set]:
            self._stream_keys_by_sid.pop(k_sid, None)
        for k_dc in [k for k in self._disconnect_events if k[0] not in keep_set]:
            self._disconnect_events.pop(k_dc, None)
            self._disconnect_by_proc.pop(k_dc, None)
            self._disconnect_legacy.pop(k_dc, None)
        self._controls_loaded_dates &= keep_set
        for dk_old in [dk for dk in self._loaded_market_partitions if dk not in keep_set]:
            self._loaded_market_partitions.pop(dk_old, None)
            self._pending_dirs.pop(dk_old, None)

    def _finalize_stream_key(self, k_st: tuple[str, str, int, str]) -> None:
        ev_list = self._stream_events.get(k_st)
        if not ev_list:
            return
        ev_list.sort(key=lambda item: (item[0], item[2] if item[2] > 0 else item[1], item[3]))
        self._stream_event_dts[k_st] = [item[0] for item in ev_list]
        pseqs = [item[2] for item in ev_list]
        is_pseq_sorted = bool(pseqs) and all(ps > 0 for ps in pseqs) and all(
            pseqs[idx] <= pseqs[idx + 1] for idx in range(len(pseqs) - 1)
        )
        self._stream_pseq_sorted[k_st] = is_pseq_sorted
        if is_pseq_sorted:
            self._stream_event_pseqs[k_st] = pseqs
        else:
            self._stream_event_pseqs.pop(k_st, None)
        k3 = (k_st[0], k_st[1], k_st[2])
        if k_st not in self._stream_keys_by_sid.setdefault(k3, []):
            self._stream_keys_by_sid[k3].append(k_st)

    def _ensure_window_loaded(
        self,
        date_keys: tuple[str, ...],
        *,
        exclude_ticker: str | None = None,
        controls_only: bool = False,
    ) -> None:
        keep_set = set(date_keys)
        if date_keys != self._active_window_keys:
            self._evict_outside_dates(keep_set)
            self._active_window_keys = date_keys
        for date_key in date_keys:
            date_dir = self._raw_dir / date_key
            if date_key not in self._controls_loaded_dates:
                self._controls_loaded_dates.add(date_key)
                global_dir = date_dir / "market=_global"
                ctrl_files = (
                    _chronological_raw_paths([p for p in global_dir.iterdir() if p.name.startswith("ws_subscription.jsonl")])
                    if global_dir.is_dir()
                    else []
                )
                touched_ctrl_keys: set[tuple[str, str, int, str]] = set()
                seen_ctrl_receipts: dict[tuple[str, str, int, int, int, str], Path] = {}
                for ctrl_p in ctrl_files:
                    def _on_bad_ctrl(bad_p: Path, phys_ln: int) -> None:
                        _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", bad_p, phys_ln)

                    c_keys = _register_path_malformed_sink(ctrl_p, _on_bad_ctrl)
                    try:
                        for src_cp, phys_cln, rec in _iter_jsonl_records_with_meta(ctrl_p):
                            r_utc = str(rec.get("received_at_utc") or "")
                            r_dt = parse_utc(r_utc)
                            ws_m = rec.get("ws_message")
                            if r_dt is None or not isinstance(ws_m, dict) or not ws_m:
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                continue
                            raw_ctype = ws_m.get("type")
                            if type(raw_ctype) is not str or raw_ctype not in (
                                "_adapter_l2_books_cleared",
                                "subscribed",
                                "ok",
                                "unsubscribed",
                                "list_subscriptions",
                            ):
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                continue
                            c_type = raw_ctype
                            r_sess = str(rec.get("session_id") or "")
                            mono_r = rec.get("monotonic_ns")
                            if type(mono_r) is int and mono_r > 0:
                                mono_i = int(mono_r)
                            else:
                                mono_i = 0
                                if self._diag_counters is not None:
                                    self._diag_counters["invalid_or_missing_raw_clocks"] = (
                                        int(self._diag_counters.get("invalid_or_missing_raw_clocks", 0)) + 1
                                    )
                            pseq_r = rec.get("adapter_proc_seq")
                            pseq_i = int(pseq_r) if type(pseq_r) is int and pseq_r > 0 else 0
                            ad_raw = rec.get("adapter_mono_ns")
                            ad_i = ad_raw if type(ad_raw) is int and ad_raw > 0 else 0
                            canon_ctrl = json.dumps(ws_m, sort_keys=True, separators=(",", ":"))
                            c_dedup = (r_sess, r_utc, mono_i, pseq_i, ad_i, canon_ctrl)
                            # Mirrored sealed/plain copies represent one receipt. Repeated
                            # IDs in the same source still violate the adapter order.
                            if seen_ctrl_receipts.setdefault(c_dedup, src_cp) != src_cp:
                                continue
                            _track_adapter_order(self._diag_counters, src_cp, phys_cln, r_sess, pseq_i, mono_i, ad_i)
                            if self._diag_counters is not None and (not pseq_i or not ad_i):
                                self._diag_counters.setdefault("_incomplete_control_clocks", set()).add(r_sess)
                            m_obj = ws_m.get("msg", {})
                            if c_type != "_adapter_l2_books_cleared" and not isinstance(m_obj, dict):
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                continue
                            if c_type == "subscribed" or (c_type in ("ok", "unsubscribed", "list_subscriptions") and "channel" in m_obj):
                                channel = m_obj.get("channel")
                                if not isinstance(channel, str) or not channel.strip():
                                    _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                    continue
                                if channel.strip() != "orderbook_delta":
                                    continue
                            if c_type == "_adapter_l2_books_cleared":
                                r_reason = ws_m.get("reason")
                                cgen_raw = ws_m.get("l2_clear_gen")
                                cgen_i = int(cgen_raw) if type(cgen_raw) is int and cgen_raw >= 0 else None
                                if type(r_reason) is not str or not r_reason or ("l2_clear_gen" in ws_m and cgen_i is None):
                                    _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                    continue
                                self._disconnect_events.setdefault((date_key, r_sess), []).append((r_dt, mono_i, pseq_i, cgen_i))
                            elif c_type == "subscribed":
                                r_sid = ws_m.get("sid") if ws_m.get("sid") is not None else m_obj.get("sid")
                                if type(r_sid) is not int or r_sid < 1:
                                    _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                                    continue
                                k4 = (date_key, r_sess, r_sid, "_control")
                                self._stream_events.setdefault(k4, []).append(
                                    (r_dt, mono_i, pseq_i, 0, "_control", True, "sid_reset")
                                )
                                touched_ctrl_keys.add(k4)
                            else:
                                r_sid = ws_m.get("sid")
                                r_seq = ws_m.get("seq")
                                if type(r_sid) is int and r_sid >= 1 and type(r_seq) is int and r_seq >= 1:
                                    self._seq_map.setdefault((date_key, r_sess, r_sid, r_seq), []).append(
                                        (r_dt, mono_i, pseq_i, "_control", True, "control_seq")
                                    )
                                    k4 = (date_key, r_sess, r_sid, "_control")
                                    self._stream_events.setdefault(k4, []).append(
                                        (r_dt, mono_i, pseq_i, r_seq, "_control", True, "control_seq")
                                    )
                                    touched_ctrl_keys.add(k4)
                                else:
                                    _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_cp, phys_cln)
                    finally:
                        _unregister_path_malformed_sink(c_keys, _on_bad_ctrl)

                for k_dc, dc_list in self._disconnect_events.items():
                    if k_dc[0] == date_key:
                        dc_list.sort(key=lambda item: (item[0], item[1]))
                        self._disconnect_by_proc[k_dc] = sorted((ev for ev in dc_list if ev[2]), key=lambda ev: ev[2])
                        self._disconnect_legacy[k_dc] = sorted((ev for ev in dc_list if not ev[2]), key=lambda ev: ev[1])
                for k_st in touched_ctrl_keys:
                    self._finalize_stream_key(k_st)

            if controls_only:
                continue

            loaded_parts = self._loaded_market_partitions.setdefault(date_key, set())
            if date_key not in self._market_dirs:
                self._market_dirs[date_key] = {
                    d.name.removeprefix("market="): d
                    for d in sorted(date_dir.iterdir()) if d.name.startswith(f"market={ALLOWED_SERIES}-") and d.is_dir()
                } if date_dir.is_dir() else {}
            if date_key not in self._pending_dirs:
                self._pending_dirs[date_key] = self._market_dirs[date_key].copy()
            pending = self._pending_dirs[date_key]
            for part_tkr, m_dir in tuple(pending.items()):
                if part_tkr == exclude_ticker:
                    continue
                del pending[part_tkr]
                loaded_parts.add(part_tkr)
                touched_part_keys: set[tuple[str, str, int, str]] = set()
                ob_files = _chronological_raw_paths([p for p in m_dir.iterdir() if p.name.startswith("orderbook_ws.jsonl")])
                seen_part_receipts: set[tuple[str, str, int, int, str]] = set()
                for ob_p in ob_files:
                    def _on_bad_sib(bad_p: Path, phys_ln: int) -> None:
                        _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", bad_p, phys_ln)

                    s_keys = _register_path_malformed_sink(ob_p, _on_bad_sib)
                    try:
                        for src_sp, phys_sln, rec in _iter_jsonl_records_with_meta(ob_p):
                            r_utc = str(rec.get("received_at_utc") or "")
                            r_dt = parse_utc(r_utc)
                            ws_m = rec.get("ws_message")
                            if r_dt is None or not isinstance(ws_m, dict):
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_sp, phys_sln)
                                continue
                            m_type = str(ws_m.get("type") or "")
                            if m_type not in ("orderbook_snapshot", "orderbook_delta"):
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_sp, phys_sln)
                                continue
                            r_sess = str(rec.get("session_id") or "")
                            mono_r = rec.get("monotonic_ns")
                            mono_i = int(mono_r) if type(mono_r) is int and mono_r > 0 else 0
                            pseq_r = rec.get("adapter_proc_seq")
                            pseq_i = int(pseq_r) if type(pseq_r) is int and pseq_r > 0 else 0
                            ad_raw = rec.get("adapter_mono_ns")
                            bid_raw = rec.get("l2_batch_id")
                            if rec.get("eval_schema_version") == 2 and self._diag_counters is not None:
                                gen_raw = rec.get("l2_clear_gen")
                                if type(gen_raw) is not int or gen_raw < 0 or type(bid_raw) is not int or bid_raw < 1:
                                    self._diag_counters["malformed_eval_schedule_metadata"] = (
                                        self._diag_counters.get("malformed_eval_schedule_metadata", 0) + 1
                                    )
                                if not pseq_i or not mono_i or type(ad_raw) is not int or ad_raw <= 0:
                                    self._diag_counters["invalid_or_missing_raw_clocks"] = (
                                        self._diag_counters.get("invalid_or_missing_raw_clocks", 0) + 1
                                    )
                            _track_adapter_order(
                                self._diag_counters, src_sp, phys_sln, r_sess, pseq_i, mono_i,
                                ad_raw if type(ad_raw) is int and ad_raw > 0 else None,
                                bid_raw if type(bid_raw) is int and bid_raw > 0 else None,
                            )
                            canon_ws = json.dumps(ws_m, sort_keys=True, separators=(",", ":"))
                            dedup_key = (r_sess, r_utc, mono_i, pseq_i, canon_ws)
                            if dedup_key in seen_part_receipts:
                                continue
                            seen_part_receipts.add(dedup_key)
                            r_sid = ws_m.get("sid")
                            r_seq = ws_m.get("seq")
                            if type(r_sid) is not int or r_sid < 1 or type(r_seq) is not int or r_seq < 1:
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_sp, phys_sln)
                                continue
                            valid_f = _is_valid_sibling_l2_frame(ws_m, part_tkr, r_utc)
                            if not valid_f:
                                _record_unique_damaged_line(self._diag_counters, "malformed_ob_frames", src_sp, phys_sln)
                            self._seq_map.setdefault((date_key, r_sess, r_sid, r_seq), []).append(
                                (r_dt, mono_i, pseq_i, part_tkr, valid_f, m_type)
                            )
                            k4 = (date_key, r_sess, r_sid, part_tkr)
                            self._stream_events.setdefault(k4, []).append(
                                (r_dt, mono_i, pseq_i, r_seq, part_tkr, valid_f, m_type)
                            )
                            touched_part_keys.add(k4)
                    finally:
                        _unregister_path_malformed_sink(s_keys, _on_bad_sib)

                for k_st in touched_part_keys:
                    self._finalize_stream_key(k_st)

    @staticmethod
    def _is_causally_after(
        a: tuple[datetime, int, int],
        b: tuple[datetime, int, int],
    ) -> bool:
        if a[2] > 0 and b[2] > 0:
            return a[2] > b[2]
        if (a[2] > 0) != (b[2] > 0) and a[1] > 0 and b[1] > 0:
            return a[1] > b[1]
        if a[0] != b[0]:
            return a[0] > b[0]
        if a[1] > 0 and b[1] > 0:
            return a[1] > b[1]
        return False

    def has_intervening_disconnect_clear(
        self,
        *,
        session_id: str,
        prev_pos: tuple[datetime, int, int],
        cur_pos: tuple[datetime, int, int],
        exclude_ticker: str | None = None,
    ) -> datetime | None:
        if not session_id:
            return None
        d_start = prev_pos[0].date()
        d_end = cur_pos[0].date()
        d_keys: list[str] = []
        cd = d_start
        while cd <= d_end:
            d_keys.append(cd.strftime("date=%Y-%m-%d"))
            cd += timedelta(days=1)
        self._ensure_window_loaded(tuple(d_keys), exclude_ticker=exclude_ticker, controls_only=True)
        for dk in d_keys:
            key = (dk, session_id)
            if prev_pos[2] and cur_pos[2]:
                events = self._disconnect_by_proc.get(key, ())
                i = bisect.bisect_right(events, prev_pos[2], key=lambda ev: ev[2])
                if i < len(events) and events[i][2] <= cur_pos[2]:
                    return events[i][0]
                legacy = self._disconnect_legacy.get(key, ())
                if not legacy:
                    continue
                if prev_pos[1] and cur_pos[1] and legacy[0][1]:
                    i = bisect.bisect_right(legacy, prev_pos[1], key=lambda ev: ev[1])
                    if i < len(legacy) and legacy[i][1] <= cur_pos[1]:
                        return legacy[i][0]
                    continue
            events = self._disconnect_events.get(key, ())
            i = bisect.bisect_right(events, prev_pos[:2], key=lambda ev: ev[:2])
            if i < len(events) and not self._is_causally_after(events[i][:3], cur_pos):
                return events[i][0]
        return None

    def _collect_bounded_sibling_events(
        self,
        *,
        session_id: str,
        sid: int,
        exclude_ticker: str,
        min_pos: tuple[datetime, int, int] | None,
        max_dt: datetime,
        max_mono_ns: int,
        max_proc_seq: int,
        strict_before_max_dt: bool = False,
    ) -> list[tuple[datetime, int, int, int, str, bool, str]]:
        d_start = (min_pos[0] if min_pos is not None else max_dt).date()
        d_end = max_dt.date()
        d_keys: list[str] = []
        cd = d_start
        while cd <= d_end:
            d_keys.append(cd.strftime("date=%Y-%m-%d"))
            cd += timedelta(days=1)
        self._ensure_window_loaded(tuple(d_keys), exclude_ticker=exclude_ticker)

        intervening: list[tuple[datetime, int, int, int, str, bool, str]] = []
        for dk in d_keys:
            for k_st in self._stream_keys_by_sid.get((dk, session_id, sid), ()):
                if k_st[3] == exclude_ticker:
                    continue
                ev_list = self._stream_events.get(k_st)
                if not ev_list:
                    continue
                pseq_sorted = bool(self._stream_pseq_sorted.get(k_st))
                if min_pos is not None and min_pos[2] > 0 and pseq_sorted:
                    lo = bisect.bisect_right(self._stream_event_pseqs[k_st], min_pos[2])
                else:
                    dt_list = self._stream_event_dts[k_st]
                    lo = bisect.bisect_left(dt_list, min_pos[0] - timedelta(seconds=5)) if min_pos is not None else 0
                for idx in range(lo, len(ev_list)):
                    ev_dt, ev_mono, ev_pseq, s_seq, s_tkr, s_valid, s_type = ev_list[idx]
                    if strict_before_max_dt and ev_dt >= max_dt:
                        break
                    if ev_dt > max_dt:
                        if not (
                            (max_proc_seq > 0 and ev_pseq > 0 and ev_pseq <= max_proc_seq)
                            or (max_proc_seq > 0 and ev_pseq == 0 and max_mono_ns > 0 and ev_mono > 0 and ev_mono <= max_mono_ns)
                        ):
                            break
                    if s_tkr == exclude_ticker:
                        continue
                    if max_proc_seq > 0 and ev_pseq > 0 and ev_pseq > max_proc_seq:
                        if pseq_sorted:
                            break
                        continue
                    if not strict_before_max_dt and (
                        (max_proc_seq > 0) != (ev_pseq > 0) or (min_pos is not None and (min_pos[2] > 0) != (ev_pseq > 0))
                    ):
                        if self._diag_counters is not None:
                            self._diag_counters["incomplete_cross_stream_proc_seq"] = (
                                int(self._diag_counters.get("incomplete_cross_stream_proc_seq", 0)) + 1
                            )
                        if max_mono_ns > 0 and ev_mono > 0 and ev_mono > max_mono_ns:
                            continue
                    s_pos = (ev_dt, ev_mono, ev_pseq)
                    if min_pos is not None:
                        if ev_dt == min_pos[0] and not (min_pos[2] > 0 and ev_pseq > 0) and not (min_pos[1] > 0 and ev_mono > 0):
                            if self._diag_counters is not None:
                                self._diag_counters["ambiguous_sibling_ties"] = int(self._diag_counters.get("ambiguous_sibling_ties", 0)) + 1
                            continue
                        if not self._is_causally_after(s_pos, min_pos):
                            continue
                    if ev_dt == max_dt:
                        if max_proc_seq > 0 and ev_pseq > 0:
                            if ev_pseq > max_proc_seq:
                                continue
                        elif max_mono_ns > 0 and ev_mono > 0:
                            if ev_mono > max_mono_ns:
                                continue
                        else:
                            if self._diag_counters is not None:
                                self._diag_counters["ambiguous_sibling_ties"] = int(self._diag_counters.get("ambiguous_sibling_ties", 0)) + 1
                            continue
                    intervening.append((ev_dt, ev_mono, ev_pseq, s_seq, s_tkr, s_valid, s_type))
        return intervening

    @staticmethod
    def _sort_intervening_events(
        intervening: list[tuple[datetime, int, int, int, str, bool, str]],
    ) -> None:
        if all(item[2] > 0 for item in intervening):
            intervening.sort(key=lambda item: (item[2], item[0], item[3]))
        else:
            intervening.sort(key=lambda item: (item[0], item[1], item[3]))

    def check_intervening_lifecycle(
        self,
        *,
        session_id: str,
        sid: int,
        exclude_ticker: str,
        prev_seq: int,
        prev_pos: tuple[datetime, int, int],
        cur_pos: tuple[datetime, int, int],
        strict_before_max_dt: bool = False,
        initial_cursor_reset: bool = False,
    ) -> tuple[bool, int, datetime | None, bool, bool]:
        """Check sibling/control frames on `(session_id, sid)` in `(prev_pos, cur_pos]`.

        Returns `(had_gap, cursor_seq, gap_dt, cursor_unanchored, saw_any_reset)`.
        """
        intervening = self._collect_bounded_sibling_events(
            session_id=session_id,
            sid=sid,
            exclude_ticker=exclude_ticker,
            min_pos=prev_pos,
            max_dt=cur_pos[0],
            max_mono_ns=cur_pos[1],
            max_proc_seq=cur_pos[2],
            strict_before_max_dt=strict_before_max_dt,
        )
        if not intervening:
            return False, prev_seq, None, initial_cursor_reset, False

        self._sort_intervening_events(intervening)
        expected: int | None = None if initial_cursor_reset else prev_seq
        cursor_reset = initial_cursor_reset
        saw_any_reset = False
        for s_dt, _, _, s_seq, _, s_valid, s_type in intervening:
            if not s_valid:
                return True, s_seq, s_dt, cursor_reset, saw_any_reset
            if s_type == "sid_reset":
                cursor_reset = True
                saw_any_reset = True
                expected = None
                continue
            if expected is None:
                if s_type != "orderbook_delta":
                    expected = s_seq
                    cursor_reset = False
                    continue
                return True, s_seq, s_dt, True, saw_any_reset
            if s_type != "orderbook_delta" and s_seq == expected:
                continue
            if s_seq != expected + 1:
                return True, s_seq, s_dt, cursor_reset, saw_any_reset
            expected = s_seq
        return False, (expected if expected is not None else prev_seq), None, cursor_reset, saw_any_reset

    def check_intervening_discontinuity(
        self,
        *,
        session_id: str,
        sid: int,
        exclude_ticker: str,
        prev_seq: int,
        prev_pos: tuple[datetime, int, int],
        cur_pos: tuple[datetime, int, int],
    ) -> tuple[bool, int, datetime | None]:
        had_gap, latest_seq, gap_dt, _, _ = self.check_intervening_lifecycle(
            session_id=session_id,
            sid=sid,
            exclude_ticker=exclude_ticker,
            prev_seq=prev_seq,
            prev_pos=prev_pos,
            cur_pos=cur_pos,
        )
        return had_gap, latest_seq, gap_dt

    def has_intervening_discontinuity(
        self,
        *,
        session_id: str,
        sid: int,
        exclude_ticker: str,
        prev_seq: int,
        prev_pos: tuple[datetime, int, int],
        cur_pos: tuple[datetime, int, int],
    ) -> tuple[bool, int]:
        had_gap, latest_seq, _ = self.check_intervening_discontinuity(
            session_id=session_id,
            sid=sid,
            exclude_ticker=exclude_ticker,
            prev_seq=prev_seq,
            prev_pos=prev_pos,
            cur_pos=cur_pos,
        )
        return had_gap, latest_seq

    def are_intervening_seqs_accounted(
        self,
        *,
        session_id: str,
        sid: int,
        exclude_ticker: str,
        start_seq: int,
        end_seq: int,
        min_dt: datetime | None,
        max_dt: datetime,
        min_mono_ns: int = 0,
        max_mono_ns: int = 0,
        min_proc_seq: int = 0,
        max_proc_seq: int = 0,
    ) -> bool:
        if end_seq < start_seq or (end_seq - start_seq) > 5000:
            return False
        min_pos = (min_dt, min_mono_ns, min_proc_seq) if min_dt is not None else None
        intervening = self._collect_bounded_sibling_events(
            session_id=session_id,
            sid=sid,
            exclude_ticker=exclude_ticker,
            min_pos=min_pos,
            max_dt=max_dt,
            max_mono_ns=max_mono_ns,
            max_proc_seq=max_proc_seq,
        )
        if not intervening:
            return False

        self._sort_intervening_events(intervening)
        if min_pos is not None:
            expected = start_seq - 1
            for _, _, _, s_seq, _, s_valid, s_type in intervening:
                if s_type == "sid_reset" or not s_valid:
                    return False
                if s_type != "orderbook_delta" and s_seq == expected:
                    continue
                if s_seq != expected + 1:
                    return False
                expected = s_seq
            return expected == end_seq

        cursor_dt: datetime | None = None
        by_seq: dict[int, list[datetime]] = {}
        for ev_dt, _, _, s_seq, _, s_valid, s_type in intervening:
            if s_valid and s_type != "sid_reset":
                by_seq.setdefault(s_seq, []).append(ev_dt)
        for s_num in range(start_seq, end_seq + 1):
            candidates = [dt for dt in by_seq.get(s_num, ()) if cursor_dt is None or dt >= cursor_dt]
            if not candidates:
                return False
            cursor_dt = min(candidates)
        return True


def _validate_ws_frame_numerics(ws_msg: dict[str, Any], msg_body: dict[str, Any], m_type: str) -> bool:
    """Reject out-of-range microsecond timestamps or extreme Decimal quantities before mutating book state."""
    for container in (msg_body, ws_msg):
        for ts_key in ("ts_ms", "sending_ts_ms", "timestamp_ms"):
            raw_ts = container.get(ts_key)
            if raw_ts is None or raw_ts == "":
                continue
            if isinstance(raw_ts, bool):
                return False
            if isinstance(raw_ts, float) and (not math.isfinite(raw_ts) or not raw_ts.is_integer()):
                return False
            try:
                val_i = int(raw_ts)
            except (TypeError, ValueError, OverflowError):
                return False
            if not (MIN_PLAUSIBLE_EXCHANGE_TS_MS <= val_i <= MAX_PLAUSIBLE_EXCHANGE_TS_MS):
                return False

    if m_type == "orderbook_snapshot":
        for ladder_key in ("yes_dollars_fp", "no_dollars_fp"):
            raw_levels = msg_body.get(ladder_key, [])
            if not isinstance(raw_levels, list):
                return False
            for lvl in raw_levels:
                if not isinstance(lvl, (list, tuple)) or len(lvl) != 2:
                    return False
                try:
                    q_dec = to_decimal(lvl[1])
                    if q_dec < ZERO or q_dec > MAX_PLAUSIBLE_BOOK_QTY:
                        return False
                except (ArithmeticError, TypeError, ValueError):
                    return False
    elif m_type == "orderbook_delta":
        if "delta_fp" not in msg_body or "price_dollars" not in msg_body:
            return False
        try:
            d_dec = to_decimal(msg_body["delta_fp"])
            if abs(d_dec) > MAX_PLAUSIBLE_BOOK_QTY:
                return False
        except (ArithmeticError, TypeError, ValueError):
            return False
    return True


class _BrokerAccountSlot:
    """Completely isolated PaperBroker + evaluation scheduler for one (arm, contract_size) pair."""

    def __init__(
        self,
        *,
        arm_name: str,
        contracts: Decimal,
        is_primary: bool,
        execution_latency_ms: int,
        depth_haircut_fraction: Decimal,
        balance_precision: Decimal,
    ) -> None:
        self.arm_name = arm_name
        self.contracts = contracts
        self.is_primary = is_primary
        self.broker = PaperBroker(
            experiment_id=f"ws_replay_{arm_name}_q{int(contracts)}",
            initial_cash_usd=Decimal("2000.0000"),
            execution_latency_ms=execution_latency_ms,
            order_timeout_ms=max(3000, execution_latency_ms * 3),
            depth_haircut_fraction=depth_haircut_fraction,
            balance_precision=balance_precision,
            fee_multiplier=ONE,
            fee_terms_confirmed=True,
            target_roi=None,
            persist_to_store=False,
        )
        self.window_attempts: dict[str, int] = {}
        self.order_seq = 0
        self.harm_stop_latched = False
        self.last_eval_dt: datetime | None = None
        self.last_eval_mono_ns: int | None = None
        self.last_top_sig: tuple[Any, ...] | None = None
        self.batch_pending_force: bool = False

    def reset_market_eval_state(self) -> None:
        self.last_eval_dt = None
        self.last_eval_mono_ns = None
        self.last_top_sig = None
        self.batch_pending_force = False

    def next_intent_id(self, prefix: str) -> str:
        self.order_seq += 1
        return f"ws_replay:{self.arm_name}:q{int(self.contracts)}:{prefix}:{self.order_seq}"

    def refresh_harm_stop(self, max_harm_losses_first_100: int) -> None:
        if self.harm_stop_latched:
            return
        closed_ordered: list[tuple[int, str, bool]] = []
        for ep_id, ledger in self.broker.episodes.items():
            meta = self.broker.episode_meta.get(ep_id) or {}
            if meta.get("state") == "closed" and ledger.total_bought_qty > ZERO:
                pnl_dec = ledger.realized_net_proceeds_usd - ledger.committed_cash_usd
                ord_num = int(meta.get("completion_ordinal") or 10**9)
                closed_ordered.append((ord_num, ep_id, pnl_dec < ZERO))
        closed_ordered.sort(key=lambda item: (item[0], item[1]))
        losses_100 = sum(1 for _, _, is_loss in closed_ordered[:100] if is_loss)
        if losses_100 >= max_harm_losses_first_100:
            self.harm_stop_latched = True


class _ArmRuntime:
    """In-memory execution and diagnostic state for one WsReplayArm across chronological settled markets."""

    def __init__(
        self,
        *,
        arm: WsReplayArm,
        execution_latency_ms: int,
        depth_haircut_fraction: Decimal,
        balance_precision: Decimal,
    ) -> None:
        self.arm = arm
        self.primary = _BrokerAccountSlot(
            arm_name=arm.name,
            contracts=arm.contracts,
            is_primary=True,
            execution_latency_ms=execution_latency_ms,
            depth_haircut_fraction=depth_haircut_fraction,
            balance_precision=balance_precision,
        )
        self.sizing_slots: dict[int, _BrokerAccountSlot] = {}
        for q_sz in (25, 50):
            if Decimal(q_sz) != arm.contracts:
                self.sizing_slots[q_sz] = _BrokerAccountSlot(
                    arm_name=arm.name,
                    contracts=Decimal(q_sz),
                    is_primary=False,
                    execution_latency_ms=execution_latency_ms,
                    depth_haircut_fraction=depth_haircut_fraction,
                    balance_precision=balance_precision,
                )
        self.evaluations_in_time_band = 0
        self.signals_emitted = 0
        self.rejection_obs: dict[str, int] = {}
        self.rejection_markets: dict[str, set[str]] = {}

    @property
    def broker(self) -> PaperBroker:
        return self.primary.broker

    def all_slots(self) -> tuple[_BrokerAccountSlot, ...]:
        return (self.primary, *self.sizing_slots.values())

    def record_rejection(self, ticker: str, reason: str) -> None:
        key = _normalize_reason_prefix(reason)
        self.rejection_obs[key] = self.rejection_obs.get(key, 0) + 1
        self.rejection_markets.setdefault(key, set()).add(ticker)


def _evaluate_single_slot_tick(
    *,
    rt: _ArmRuntime,
    slot: _BrokerAccountSlot,
    market_meta: dict[str, Any],
    book: OrderBookState,
    decision_utc: str,
    seconds_to_close: float,
    seconds_elapsed: float,
    book_age_s: float,
    get_fv_info: Any,
    friction_cache: dict[tuple[str, Decimal], dict[str, Any]],
    fee_confirmed: bool,
    fee_mult: Decimal,
    balance_precision: Decimal,
) -> None:
    """Run causal decision logic for ONE isolated `_BrokerAccountSlot` without reading or mutating any sibling slot."""
    arm = rt.arm
    ticker = str(market_meta["ticker"])

    open_ep = slot.broker.open_episode_for_ticker(ticker)
    if open_ep is not None:
        pending = slot.broker.active_orders_for_episode(open_ep.episode_id)
        if pending or open_ep.open_quantity <= ZERO:
            return
        if not book.is_usable or book.crossed_book or book.invalid_levels_count > 0:
            return
        if book_age_s > arm.max_book_age_seconds:
            return
        min_arrival_sec = (slot.broker.execution_latency_ms / 1000.0) + 0.5
        if seconds_to_close <= min_arrival_sec:
            return
        fv_info = get_fv_info()
        if fv_info is None or not fv_info.get("eligible_data") or fv_info.get("missing_locked_slots", 0) != 0:
            return
        side_bids = book.bids_descending(open_ep.side)
        if not side_bids:
            return
        eval_res = open_ep.evaluate_liquidation(side_bids)
        if not eval_res["fully_fillable"]:
            return
        rem_liq = float(eval_res["remaining_liquidation_net_usd"])
        open_q_f = float(open_ep.open_quantity)
        net_bid_per_c = rem_liq / open_q_f if open_q_f > 0 else 0.0
        p_hi = float(fv_info[f"p_{open_ep.side}_upper"])
        if net_bid_per_c > p_hi + arm.fair_value_exit_margin:
            sell_quote = walk_book_to_sell(
                side_bids,
                open_ep.open_quantity,
                precision=open_ep.balance_precision,
                multiplier=open_ep.fee_multiplier,
            )
            if sell_quote.fully_fillable and sell_quote.worst_fill_price is not None:
                slot.broker.submit_order_intent(
                    intent_id=slot.next_intent_id("exit"),
                    episode_id=open_ep.episode_id,
                    ticker=ticker,
                    side=open_ep.side,
                    side_action="sell",
                    quantity=open_ep.open_quantity,
                    submitted_at_utc=decision_utc,
                    limit_price=sell_quote.worst_fill_price,
                    min_net_proceeds_per_contract=Decimal(str(p_hi)) + Decimal(str(arm.fair_value_exit_margin)),
                    reason="fair_value_overpriced_bid_exit",
                    time_in_force="ioc",
                    market_close_utc=market_meta.get("close_time"),
                )
        return

    min_safe_close_s = max(
        arm.min_seconds_remaining_to_enter,
        (slot.broker.execution_latency_ms / 1000.0) + 2.0,
    )
    if (
        seconds_elapsed < arm.min_seconds_elapsed
        or seconds_to_close < min_safe_close_s
        or seconds_to_close > arm.max_seconds_remaining_to_enter
    ):
        return

    if slot.window_attempts.get(ticker, 0) >= 1:
        return

    def _rej(reason: str) -> None:
        if slot.is_primary:
            rt.record_rejection(ticker, reason)

    if slot.is_primary:
        rt.evaluations_in_time_band += 1

    if slot.harm_stop_latched:
        _rej("holding_cash_safety_gate")
        return
    if not fee_confirmed:
        _rej("fee_multiplier_not_loaded")
        return
    if not book.is_usable or book.crossed_book or book.invalid_levels_count > 0:
        _rej("unusable_or_crossed_book")
        return
    if book_age_s > arm.max_book_age_seconds:
        _rej("stale_orderbook_age")
        return

    fv_info = get_fv_info()
    if fv_info is None or not fv_info.get("eligible_data"):
        _rej(f"brti_fair_value_unavailable ({(fv_info or {}).get('reason', 'missing_ring')})")
        return
    if arm.enforce_macro_blackout and fv_info.get("macro_blackout_active"):
        _rej("scheduled_macro_release_blackout")
        return
    if not fv_info.get("jump_5s_coverage_ok", True):
        _rej("missing_5s_brti_jump_shock_reference")
        return
    if not fv_info.get("avg60_verified", False) or int(fv_info.get("avg60_coverage_slots") or 0) < 60:
        _rej("unverified_brti_trailing_avg60")
        return
    if fv_info.get("jump_shock_detected"):
        _rej("brti_jump_shock_circuit_breaker")
        return
    if fv_info.get("missing_locked_slots", 0) > 0:
        _rej("missing_locked_brti_slots")
        return

    k_locked = int(fv_info["locked_ticks_count"])
    if not (arm.min_locked_settlement_ticks <= k_locked <= arm.max_locked_settlement_ticks):
        _rej("locked_ticks_outside_band")
        return
    if float(fv_info["abs_projected_gap_usd"]) < arm.min_projected_gap_usd:
        _rej("projected_gap_below_min")
        return
    if (
        arm.min_required_flip_move_usd is not None
        and fv_info.get("required_flip_move_usd") is not None
        and float(fv_info["required_flip_move_usd"]) < arm.min_required_flip_move_usd
    ):
        _rej("required_flip_move_below_min")
        return
    if arm.min_abs_z_score is not None and abs(float(fv_info.get("z_yes") or 0.0)) < arm.min_abs_z_score:
        _rej("vol_scaled_z_below_min")
        return

    p_y_lo = float(fv_info.get("p_yes_lower") or 0.0)
    p_n_lo = float(fv_info.get("p_no_lower") or 0.0)
    signed_gap = float(fv_info.get("signed_clearance_yes_usd") or 0.0)
    no_favored = (p_n_lo > p_y_lo) or (p_n_lo == p_y_lo and signed_gap < 0.0)
    fav_side = "no" if no_favored else "yes"
    candidate_sides = ("no", "yes") if no_favored else ("yes", "no")

    price_ranges = market_meta.get("price_ranges")
    side_rejects: dict[str, str] = {}
    best_candidate: dict[str, Any] | None = None

    for side_key in candidate_sides:
        cache_key = (side_key, slot.contracts)
        fr = friction_cache.get(cache_key)
        if fr is None:
            fr = audit_entry_friction(
                side=side_key,
                asks_ascending=book.asks_ascending(side_key),
                bids_descending=book.bids_descending(side_key),
                contracts=slot.contracts,
                price_ranges=price_ranges,
                precision=balance_precision,
                multiplier=fee_mult,
                target_roi=None,
            )
            friction_cache[cache_key] = fr

        if not fr["eligible_for_study_entry"]:
            side_rejects[side_key] = str(fr["ineligible_reasons"][0])
            continue
        ask_dec = Decimal(fr["best_ask_dollars"])
        worst_fill_dec = Decimal(fr["entry_quote"]["worst_fill_price"])
        if ask_dec < arm.min_entry_ask:
            side_rejects[side_key] = "entry_ask_outside_selective_band"
            continue
        if ask_dec > arm.max_entry_ask or worst_fill_dec > arm.max_entry_ask:
            side_rejects[side_key] = "entry_worst_fill_above_cap"
            continue
        spread_dec = Decimal(fr["spread_dollars"])
        eff_max_spread = (
            max(arm.max_spread_dollars, _downward_grid_step_for_ask(ask_dec, price_ranges))
            if arm.tick_grid_aware_spread
            else arm.max_spread_dollars
        )
        if spread_dec > eff_max_spread:
            side_rejects[side_key] = "spread_exceeds_max"
            continue

        p_lo = float(fv_info[f"p_{side_key}_lower"])
        cost_per_c = float(Decimal(fr["committed_cash_C_usd"]) / slot.contracts)
        net_edge = p_lo - cost_per_c
        if net_edge < arm.min_fair_value_edge:
            side_rejects[side_key] = "insufficient_brti_fair_value_edge"
            continue
        if best_candidate is None or net_edge > best_candidate["net_edge"]:
            best_candidate = {
                "side": side_key,
                "p_lo": p_lo,
                "net_edge": net_edge,
                "worst_fill_limit": worst_fill_dec,
            }

    if best_candidate is None:
        _rej(side_rejects.get(fav_side) or next(iter(side_rejects.values()), "no_eligible_side"))
        return

    worst_fill_limit = best_candidate["worst_fill_limit"]
    req_reserve = net_buy_cost(
        worst_fill_limit,
        slot.contracts,
        precision=balance_precision,
        multiplier=fee_mult,
    )
    if req_reserve > slot.broker.available_cash_usd:
        _rej("insufficient_available_paper_cash")
        return

    ep_num = slot.window_attempts.get(ticker, 0) + 1
    ep_id = f"ws_replay:{arm.name}:q{int(slot.contracts)}:{ticker}:{ep_num}"
    max_net_c = Decimal(str(best_candidate["p_lo"])) - Decimal(str(arm.min_fair_value_edge))
    if not slot.broker.fee_terms_confirmed or slot.broker.fee_multiplier != fee_mult:
        slot.broker.set_fee_multiplier(fee_mult)
    slot.broker.submit_order_intent(
        intent_id=slot.next_intent_id("entry"),
        episode_id=ep_id,
        ticker=ticker,
        side=best_candidate["side"],
        side_action="buy",
        quantity=slot.contracts,
        submitted_at_utc=decision_utc,
        limit_price=worst_fill_limit,
        max_net_cost_per_contract=max_net_c,
        reason="ws_replay_brti_fair_value_entry",
        time_in_force="ioc",
        market_close_utc=market_meta.get("close_time"),
        spec_hash=arm.name,
    )
    slot.window_attempts[ticker] = ep_num
    if slot.is_primary:
        rt.signals_emitted += 1


def _summarize_slot_downside(slot: _BrokerAccountSlot) -> dict[str, Any]:
    """Summarize exact Decimal realized P&L, fees, drawdown, streaks, and zero-residual check for one PaperBroker slot."""
    closed_items: list[tuple[int, str, Any, dict[str, Any]]] = []
    for ep_id, ledger in slot.broker.episodes.items():
        meta = slot.broker.episode_meta.get(ep_id) or {}
        if meta.get("state") == "closed" and ledger.total_bought_qty > ZERO:
            if ledger.open_quantity != ZERO:
                raise RuntimeError(f"Unexplained residual open_quantity {ledger.open_quantity} on closed episode {ep_id}")
            ord_idx = int(meta.get("completion_ordinal") or 10**9)
            closed_items.append((ord_idx, ep_id, ledger, meta))
    closed_items.sort(key=lambda item: (item[0], item[1]))

    total_pnl = ZERO
    total_fees = ZERO
    peak_pnl = ZERO
    max_dd = ZERO
    max_single_loss = ZERO
    max_catastrophe = ZERO
    cur_lose_streak = 0
    max_lose_streak = 0
    wins = 0
    losses = 0
    flat = 0

    for _, _, ledger, _ in closed_items:
        pnl = ledger.realized_net_proceeds_usd - ledger.committed_cash_usd
        total_pnl += pnl
        total_fees += ledger.total_fees_usd
        if total_pnl > peak_pnl:
            peak_pnl = total_pnl
        dd = peak_pnl - total_pnl
        if dd > max_dd:
            max_dd = dd
        cat_i = max(ledger.committed_cash_usd, abs(pnl) if pnl < ZERO else ZERO)
        if cat_i > max_catastrophe:
            max_catastrophe = cat_i
        if pnl > ZERO:
            wins += 1
            cur_lose_streak = 0
        elif pnl < ZERO:
            losses += 1
            cur_lose_streak += 1
            max_lose_streak = max(max_lose_streak, cur_lose_streak)
            if abs(pnl) > max_single_loss:
                max_single_loss = abs(pnl)
        else:
            flat += 1
            cur_lose_streak = 0

    return {
        "contracts": int(slot.contracts),
        "harm_stop_latched": slot.harm_stop_latched,
        "completed_episodes": len(closed_items),
        "wins": wins,
        "losses": losses,
        "flat": flat,
        "total_net_pnl_usd": _round4(total_pnl),
        "total_fees_usd": _round4(total_fees),
        "max_drawdown_usd": _round4(max_dd),
        "max_losing_streak": max_lose_streak,
        "max_single_loss_usd": _round4(max_single_loss),
        "one_more_loss_surplus_usd": _round4(total_pnl - max_catastrophe),
    }


def _summarize_arm_runtime(rt: _ArmRuntime) -> dict[str, Any]:
    buy_orders = [o for o in rt.broker.orders.values() if o.side_action == "buy"]
    orders_submitted = len(buy_orders)
    orders_filled_full = sum(1 for o in buy_orders if o.filled_qty >= o.requested_qty and o.requested_qty > ZERO)
    orders_partial = sum(1 for o in buy_orders if ZERO < o.filled_qty < o.requested_qty)
    orders_filled_any = orders_filled_full + orders_partial
    orders_unfilled = sum(1 for o in buy_orders if o.filled_qty == ZERO)

    fill_delays_ms: list[float] = []
    for o in buy_orders:
        if o.fills:
            sub_dt = parse_utc(o.submitted_at_utc)
            fill_dt = parse_utc(str(o.fills[0].get("at_utc") or ""))
            if sub_dt is not None and fill_dt is not None:
                fill_delays_ms.append(max(0.0, (fill_dt - sub_dt).total_seconds() * 1000.0))

    closed_eps_for_gate: list[dict[str, Any]] = []
    total_fees = ZERO
    for ep_id, ledger in rt.broker.episodes.items():
        meta = rt.broker.episode_meta.get(ep_id) or {}
        if meta.get("state") == "closed" and ledger.total_bought_qty > ZERO:
            pnl_dec = ledger.realized_net_proceeds_usd - ledger.committed_cash_usd
            total_fees += ledger.total_fees_usd
            closed_eps_for_gate.append(
                {
                    "episode_id": ep_id,
                    "ticker": ledger.ticker,
                    "side": ledger.side,
                    "opened_at_utc": meta.get("opened_at_utc"),
                    "closed_at_utc": meta.get("closed_at_utc"),
                    "completion_ordinal": meta.get("completion_ordinal"),
                    "filled_qty": format(ledger.total_bought_qty, "f"),
                    "committed_cash_usd": format(ledger.committed_cash_usd, "f"),
                    "realized_net_proceeds_usd": format(ledger.realized_net_proceeds_usd, "f"),
                    "net_pnl_usd": format(pnl_dec, "f"),
                    "exit_reason": meta.get("exit_reason"),
                }
            )

    qg = evaluate_qualification_gate(
        closed_eps_for_gate,
        num_registered_policies=1,
        max_harm_losses_first_100=FAIR_VALUE_SETTLEMENT_POLICY.max_harm_losses_first_100,
        latched_harm_stop=rt.primary.harm_stop_latched,
    )

    sizing_primary = _summarize_slot_downside(rt.primary)
    sizing_map: dict[str, dict[str, Any]] = {}
    for q_sz in sorted(rt.sizing_slots):
        sizing_map[str(q_sz)] = _summarize_slot_downside(rt.sizing_slots[q_sz])
    sizing_map[str(int(rt.arm.contracts))] = sizing_primary

    rej_sorted = {
        k: {
            "observations": count,
            "distinct_markets": len(rt.rejection_markets.get(k, set())),
        }
        for k, count in sorted(
            rt.rejection_obs.items(),
            key=lambda kv: (-len(rt.rejection_markets.get(kv[0], set())), -kv[1], kv[0]),
        )
    }

    return {
        "name": rt.arm.name,
        "description": rt.arm.description,
        "harm_stop_latched": rt.primary.harm_stop_latched,
        "evaluations_in_time_band": rt.evaluations_in_time_band,
        "signals_emitted": rt.signals_emitted,
        "orders_submitted": orders_submitted,
        "orders_filled": orders_filled_any,
        "orders_filled_full": orders_filled_full,
        "orders_partially_filled": orders_partial,
        "orders_unfilled_cancelled": orders_unfilled,
        "quote_survival_rate": round(orders_filled_any / orders_submitted, 4) if orders_submitted > 0 else None,
        "mean_fill_delay_ms": round(sum(fill_delays_ms) / len(fill_delays_ms), 2) if fill_delays_ms else None,
        "max_fill_delay_ms": round(max(fill_delays_ms), 2) if fill_delays_ms else None,
        "completed_episodes": qg["episodes"],
        "wins": qg["wins"],
        "losses": qg["losses"],
        "flat": qg["flat"],
        "total_net_pnl_usd": qg["total_net_pnl_usd"],
        "total_fees_usd": _round4(total_fees),
        "avg_win_usd": qg["avg_win_usd"],
        "avg_loss_usd": qg["avg_loss_usd"],
        "max_drawdown_usd": qg["max_drawdown_usd"],
        "max_losing_streak": sizing_primary["max_losing_streak"],
        "max_single_loss_usd": sizing_primary["max_single_loss_usd"],
        "one_more_loss_surplus_usd": qg["one_more_loss_surplus_usd"],
        "ending_cash_usd": _round4(rt.broker.cash_balance_usd),
        "qualification_gate": qg,
        "favorite_rejection_reasons": rej_sorted,
        "downside_sizing_comparison": sizing_map,
        "episodes_sample": closed_eps_for_gate[:25],
    }


def run_ws_brti_replay_study(
    *,
    store: Any,
    raw_dir: Path,
    arms: Sequence[WsReplayArm] = DEFAULT_WS_REPLAY_ARMS,
    since_utc: str | None = None,
    until_utc: str | None = None,
    execution_latency_ms: int = 250,
    depth_haircut_fraction: Decimal = ONE,
    eval_min_interval_ms: int = 250,
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """Replay recorded raw WebSocket L2 orderbooks + 1s BRTI ticks in strict causal receipt order."""
    started_mono = time.monotonic()
    since_dt, until_dt, execution_latency_ms, haircut_dec, eval_min_interval_ms, prec_dec = (
        validate_replay_env_and_params(
            since_utc=since_utc,
            until_utc=until_utc,
            execution_latency_ms=execution_latency_ms,
            depth_haircut_fraction=depth_haircut_fraction,
            eval_min_interval_ms=eval_min_interval_ms,
            balance_precision=balance_precision,
        )
    )

    candidate_tickers: set[str] = set()
    raw_tickers: set[str] = set()
    if store is not None:
        candidate_tickers.update(store.get_observed_market_tickers())
        if hasattr(store, "_read_conn") and hasattr(store, "_read_lock"):
            with store._read_lock:
                for r in store._read_conn.execute(
                    "SELECT ticker FROM markets WHERE COALESCE(source_kind, '') != 'historical_package'"
                ).fetchall():
                    if r[0]:
                        candidate_tickers.add(str(r[0]))
    if raw_dir.exists():
        for ob_p in raw_dir.glob(f"date=*/market={ALLOWED_SERIES}-*/orderbook_ws.jsonl*"):
            mkt_dir = ob_p.parent.name
            if mkt_dir.startswith("market="):
                t_name = mkt_dir[len("market=") :]
                candidate_tickers.add(t_name)
                raw_tickers.add(t_name)

    settled_markets: list[tuple[datetime, str, dict[str, Any], list[Path]]] = []
    for ticker in sorted(candidate_tickers):
        if not is_valid_kxbtc15m_ticker(ticker):
            continue
        mkt = store.get_market(ticker) if store is not None else None
        if not is_terminal_settled_market_row(mkt):
            continue
        assert mkt is not None
        if str(mkt.get("source_kind") or "") == "historical_package" and ticker not in raw_tickers:
            continue
        series_raw = mkt.get("series_ticker")
        if series_raw is not None and str(series_raw).strip() not in ("", ALLOWED_SERIES):
            continue
        close_dt = parse_utc(mkt.get("close_time"))
        if close_dt is None:
            continue
        if since_dt is not None and close_dt < since_dt:
            continue
        if until_dt is not None and close_dt > until_dt:
            continue
        safe = _safe_segment(ticker)
        ob_paths = (
            [
                p
                for p in raw_dir.glob(f"date=*/market={safe}/orderbook_ws.jsonl*")
                if p.name.endswith((".jsonl", ".jsonl.gz"))
            ]
            if raw_dir.exists()
            else []
        )
        settled_markets.append((close_dt, ticker, mkt, ob_paths))

    settled_markets.sort(key=lambda item: (item[0], item[1]))

    runtimes = [
        _ArmRuntime(
            arm=arm,
            execution_latency_ms=execution_latency_ms,
            depth_haircut_fraction=haircut_dec,
            balance_precision=prec_dec,
        )
        for arm in arms
    ]
    min_eval_delta = timedelta(milliseconds=eval_min_interval_ms)
    harm_limit = FAIR_VALUE_SETTLEMENT_POLICY.max_harm_losses_first_100
    fee_timeline = _SeriesFeeTimeline(raw_dir=raw_dir, store=store)

    cal_buckets: dict[str, dict[str, Any]] = {
        b_name: {
            "observations": 0,
            "markets": set(),
            "sum_p_lower": 0.0,
            "sum_p_upper": 0.0,
            "sum_ask": 0.0,
            "ask_count": 0,
            "wins": 0,
        }
        for b_name, _, _ in CALIBRATION_BUCKETS
    }
    market_favorite_60s_benchmark = {
        "eligible_markets": 0,
        "wins": 0,
        "total_net_pnl_usd": ZERO,
        "total_fees_usd": ZERO,
    }
    benchmark_broker = PaperBroker(
        experiment_id="ws_replay_bench_t60_fav",
        initial_cash_usd=Decimal("1000000.0000"),
        execution_latency_ms=execution_latency_ms,
        order_timeout_ms=max(3000, execution_latency_ms * 3),
        depth_haircut_fraction=haircut_dec,
        balance_precision=prec_dec,
        fee_multiplier=ONE,
        fee_terms_confirmed=True,
        target_roi=None,
        persist_to_store=False,
    )
    bench_order_seq = 0

    diag_counters: dict[str, Any] = {
        "_seen_damaged_lines": set(),
        "brti_receipts_loaded": 0,
        "brti_sql_fallback_rows": 0,
        "malformed_brti_frames": 0,
        "malformed_ob_frames": 0,
        "backward_raw_brti_records": 0,
        "backward_raw_ob_records": 0,
        "cross_session_timestamp_ties": 0,
        "cross_stream_processing_inversions": 0,
        "unresolved_fee_ties": 0,
        "unverified_fee_transition_clocks": 0,
        "ambiguous_sibling_ties": 0,
        "missing_unforced_coalesce_clocks": 0,
        "cross_session_book_brti_mismatches": 0,
        "invalid_or_missing_raw_clocks": 0,
        "incomplete_eval_schedule_metadata": 0,
        "malformed_eval_schedule_metadata": 0,
        "contradictory_eval_schedule_metadata": 0,
        "contradictory_recorded_eval_fee_terms": 0,
        "recorded_adapter_eval_exceptions": 0,
        "incomplete_cross_stream_proc_seq": 0,
        "missing_subscription_control_evidence": 0,
    }
    sub_seq_index = _SubscriptionSeqIndex(raw_dir, diag_counters=diag_counters)

    def _build_unique_arms_summary(rts: Sequence[_ArmRuntime]) -> tuple[dict[str, Any], bool, _ArmRuntime | None]:
        out: dict[str, Any] = {}
        reserved_names = {rt_item.arm.name for rt_item in rts}
        had_dup = len(reserved_names) < len(rts)
        used_keys: set[str] = set()
        emitted_ctrl: _ArmRuntime | None = None
        for rt_item in rts:
            base_nm = rt_item.arm.name
            if base_nm not in used_keys:
                out_key = base_nm
                if out_key == DEFAULT_WS_REPLAY_ARMS[0].name:
                    emitted_ctrl = rt_item
            else:
                had_dup = True
                sfx = 2
                while f"{base_nm}__duplicate_{sfx}" in used_keys or f"{base_nm}__duplicate_{sfx}" in reserved_names:
                    sfx += 1
                out_key = f"{base_nm}__duplicate_{sfx}"
            used_keys.add(out_key)
            out[out_key] = _summarize_arm_runtime(rt_item)
        assert len(out) == len(rts)
        return out, had_dup, emitted_ctrl

    if not settled_markets:
        empty_arms_out, _, _ = _build_unique_arms_summary(runtimes)
        return {
            "generated_at_utc": utc_iso(datetime.now(timezone.utc)),
            "elapsed_seconds": round(time.monotonic() - started_mono, 3),
            "parameters": {
                "since_utc": since_utc,
                "until_utc": until_utc,
                "execution_latency_ms": execution_latency_ms,
                "depth_haircut_fraction": format(haircut_dec, "f"),
                "eval_min_interval_ms": eval_min_interval_ms,
                "balance_precision": format(prec_dec, "f"),
                "paper_only": True,
                "auto_promote_live": False,
            },
            "dataset_summary": {
                "distinct_settled_markets": 0,
                "markets_with_ws_books": 0,
                "markets_with_brti_coverage": 0,
                "markets_missing_brti_coverage_tickers": [],
                "markets_missing_ws_orderbook_files": 0,
                "markets_skipped_unconfirmed_fee_multiplier": 0,
                "markets_with_assumed_fee_multiplier": 0,
                "fee_terms_provenance": "no_markets_selected",
                "fee_provenance_verified": False,
                "evaluation_scheduling_mode": "no_markets_selected",
                "control_equivalence_certified": False,
                "control_equivalence_unverified_reasons": ["no_markets_selected"],
                "total_ws_book_messages_processed": 0,
                "total_brti_receipts_loaded": 0,
                "malformed_brti_frames_rejected": 0,
                "malformed_ws_book_frames_rejected": 0,
                "markets_with_complete_60s_brti": 0,
                "markets_with_complete_60s_brti_causal_at_close": 0,
                "settlement_expiration_compared": 0,
                "settlement_reconstruction_exact_matches": 0,
                "sequence_gap_events": 0,
                "markets_with_sequence_gaps": 0,
                "final_60s_unusable_or_stale_seconds": 0.0,
                "final_60s_unusable_or_stale_feed_seconds": 0.0,
                "final_60s_missing_brti_slots": 0,
                "cross_session_timestamp_ties": 0,
                "cross_stream_processing_inversions": 0,
                "backward_raw_records_detected": 0,
            },
            "benchmarks": {
                "hold_cash_net_pnl_usd": 0.0,
                "buy_market_favorite_at_60s": {
                    "sampling_window_seconds_to_close": [55.0, 62.0],
                    "execution_assumption": "instantaneous_100c_depth_walk_estimate_with_companion_broker_simulation",
                    "eligible_markets": 0,
                    "wins": 0,
                    "win_rate": None,
                    "total_net_pnl_usd": 0.0,
                    "total_fees_usd": 0.0,
                    "executable_simulated_fills": 0,
                    "executable_total_net_pnl_usd": 0.0,
                    "executable_total_fees_usd": 0.0,
                },
            },
            "forecast_calibration_1s": {
                b_name: {
                    "observations": 0,
                    "distinct_markets": 0,
                    "mean_p_lower": None,
                    "mean_p_upper": None,
                    "empirical_win_rate": None,
                    "win_rate_minus_p_lower": None,
                    "mean_best_ask_when_offered": None,
                    "offered_observations": 0,
                }
                for b_name, _, _ in CALIBRATION_BUCKETS
            },
            "arms": empty_arms_out,
        }

    earliest_open = min(
        (parse_utc(m.get("open_time")) or (c_dt - timedelta(minutes=15)))
        for c_dt, _, m, _ in settled_markets
    )
    latest_close = settled_markets[-1][0]
    brti_min_dt = earliest_open - timedelta(minutes=45)
    brti_max_dt = latest_close + timedelta(seconds=10)

    brti_iter = _iter_merged_brti_stream(
        raw_dir=raw_dir,
        store=store,
        min_dt=brti_min_dt,
        max_dt=brti_max_dt,
        diag_counters=diag_counters,
    )
    brti_buf: deque[_BrtiReceiptEvent] = deque()
    brti_exhausted = False

    def _peek_or_buffer_brti_until(limit_dt: datetime) -> None:
        nonlocal brti_exhausted
        while not brti_exhausted and (not brti_buf or brti_buf[-1].recv_dt <= limit_dt):
            nxt = next(brti_iter, None)
            if nxt is None:
                brti_exhausted = True
                break
            brti_buf.append(nxt)

    ring = BrtiRingBuffer(max_seconds=2400)
    brti_tick_provenance: OrderedDict[int, _BrtiReceiptEvent] = OrderedDict()
    markets_with_ws_books = 0
    markets_missing_ob_files = 0
    markets_unconfirmed_fee = 0
    markets_assumed_fee = 0
    markets_with_complete_60s_brti = 0
    markets_with_complete_60s_causal = 0
    settlement_exact_matches = 0
    settlement_compared = 0
    sequence_gap_events = 0
    markets_with_sequence_gaps = 0
    final_60s_unusable_or_stale_seconds = 0.0
    final_60s_unusable_or_stale_feed_seconds = 0.0
    final_60s_missing_brti_slots = 0
    total_ws_book_messages = 0
    any_l2_missing_batch_marker = False
    any_l2_with_batch_marker = False
    markets_without_fee_evidence = 0
    markets_with_incomplete_batch = 0
    markets_with_brti_coverage = 0
    markets_missing_brti_tickers: list[str] = []

    def _append_brti_to_ring(ev: _BrtiReceiptEvent) -> None:
        ring.append(
            source_ts_ms=ev.source_ts_ms,
            received_at_utc=ev.recv_utc,
            value=ev.value,
            avg_60s_value=ev.avg_60s_value,
            avg_60s_window_size=ev.avg_60s_window_size,
            final_15m_avg_value=ev.final_15m_avg_value,
            final_15m_window_size=ev.final_15m_window_size,
        )
        brti_tick_provenance[ev.source_ts_ms] = ev
        brti_tick_provenance.move_to_end(ev.source_ts_ms)
        while len(brti_tick_provenance) > 2600:
            brti_tick_provenance.popitem(last=False)

    def _hydrate_ring_for_session(target_sess: str, as_of: datetime) -> None:
        nonlocal ring
        cutoff = int(as_of.timestamp() * 1000) - ring.max_seconds * 1000
        recent = [e for e in brti_tick_provenance.values() if e.source_ts_ms >= cutoff]
        if not any(not e.from_sql_fallback and e.session_id != target_sess for e in recent):
            return
        stored = _startup_brti_ticks(store, as_of)
        ring = BrtiRingBuffer(max_seconds=2400)
        brti_tick_provenance.clear()
        for ev in recent:
            if ev.from_sql_fallback or ev.session_id == target_sess:
                _append_brti_to_ring(ev)
                continue
            hydrated = stored.get(ev.source_ts_ms)
            if (
                not ev.session_id or hydrated is None
                or float(hydrated.value) != float(ev.value)
                or (hydrated.avg_60s_value is None) != (ev.avg_60s_value is None)
                or (ev.avg_60s_value is not None and float(hydrated.avg_60s_value) != float(ev.avg_60s_value))
                or hydrated.avg_60s_window_size != ev.avg_60s_window_size
            ):
                diag_counters["cross_session_book_brti_mismatches"] += 1
            if hydrated is not None:
                _append_brti_to_ring(hydrated)

    def _drain_brti_incrementally_before(target_dt: datetime) -> None:
        """Advance BRTI ring across intermarket gaps in O(1) memory without buffering entire multi-day gaps."""
        nonlocal brti_exhausted
        while brti_buf and brti_buf[0].recv_dt < target_dt:
            _append_brti_to_ring(brti_buf.popleft())
        if not brti_buf and not brti_exhausted:
            while not brti_exhausted:
                nxt = next(brti_iter, None)
                if nxt is None:
                    brti_exhausted = True
                    break
                if nxt.recv_dt < target_dt:
                    _append_brti_to_ring(nxt)
                else:
                    brti_buf.append(nxt)
                    break

    for close_dt, ticker, mkt, ob_paths in settled_markets:
        norm_result = normalized_terminal_market_result(mkt)
        if norm_result not in ("yes", "no"):
            continue
        outcome_yes = norm_result == "yes"
        open_dt = parse_utc(mkt.get("open_time")) or (close_dt - timedelta(minutes=15))
        close_utc_str = str(mkt["close_time"])
        if not ob_paths:
            markets_missing_ob_files += 1

        for rt_i in runtimes:
            for slot_i in rt_i.all_slots():
                slot_i.reset_market_eval_state()

        ok_strike, strike_type, strike_val, round_digits = _extract_market_strike_and_digits(mkt)
        book = OrderBookState(ticker=ticker)
        active_sid_key: tuple[str, int] | None = None
        active_sid_cursor_reset = False
        active_ob_session_id: str = ""
        active_book_clear_gen: int | None = None
        prev_valid_ob_dt: datetime | None = None
        prev_valid_ob_mono: int = 0
        prev_valid_ob_pseq: int = 0
        last_l2_batch_boundary: bool | None = None
        open_batch_session_sid: tuple[str, Any, int | None] | None = None
        last_batch_by_session: dict[str, int] = {}
        market_had_unfinished_batch = False
        market_had_ws_book = False
        market_had_gap = False
        market_checked_fee = False
        market_saw_unconfirmed_fee = False
        market_saw_assumed_fee = False
        ctrl_ref_slot = (
            next(
                (rt_i.primary for rt_i in runtimes if rt_i.arm == DEFAULT_WS_REPLAY_ARMS[0]),
                next((rt_i.primary for rt_i in runtimes if rt_i.arm.name == "control_exp004"), runtimes[0].primary),
            )
            if runtimes
            else None
        )
        ctrl_orders_before = len(ctrl_ref_slot.broker.orders) if ctrl_ref_slot is not None else 0
        bench_60s_recorded = False
        seen_cal_seconds: set[int] = set()

        # O(1)-memory final-60s freshness accumulators (both feed-valid and non-empty quote-liquid)
        win_60_start = close_dt - timedelta(seconds=60)
        fresh_feed_60s = 0.0
        fresh_feed_cursor = win_60_start
        fresh_liquid_60s = 0.0
        fresh_liquid_cursor = win_60_start
        cur_valid_start: datetime | None = None
        cur_valid_max_end: datetime | None = None
        cur_valid_has_quotes: bool = False

        def _close_valid_interval_at(cut_dt: datetime) -> None:
            nonlocal cur_valid_start, cur_valid_max_end, cur_valid_has_quotes
            nonlocal fresh_feed_60s, fresh_feed_cursor, fresh_liquid_60s, fresh_liquid_cursor
            if cur_valid_start is not None and cur_valid_max_end is not None:
                end_dt = min(cut_dt, cur_valid_max_end, close_dt)
                a_feed = max(win_60_start, fresh_feed_cursor, cur_valid_start)
                if end_dt > a_feed:
                    fresh_feed_60s += (end_dt - a_feed).total_seconds()
                    fresh_feed_cursor = end_dt
                if cur_valid_has_quotes:
                    a_liq = max(win_60_start, fresh_liquid_cursor, cur_valid_start)
                    if end_dt > a_liq:
                        fresh_liquid_60s += (end_dt - a_liq).total_seconds()
                        fresh_liquid_cursor = end_dt
            cur_valid_start = None
            cur_valid_max_end = None
            cur_valid_has_quotes = False

        def _open_valid_interval_from_book(recv_dt_now: datetime) -> None:
            nonlocal cur_valid_start, cur_valid_max_end, cur_valid_has_quotes
            _close_valid_interval_at(recv_dt_now)
            if (
                book.source_mode == "ws_stream"
                and book.is_usable
                and not book.crossed_book
                and book.invalid_levels_count == 0
            ):
                max_end = recv_dt_now + timedelta(seconds=1.5)
                if book.exchange_ts_ms is not None and book.exchange_ts_ms > 0:
                    try:
                        exch_dt = datetime.fromtimestamp(book.exchange_ts_ms / 1000.0, tz=timezone.utc)
                    except (OSError, OverflowError, ValueError):
                        return
                    if (recv_dt_now - exch_dt).total_seconds() < -5.0:
                        return
                    max_end = min(max_end, exch_dt + timedelta(seconds=1.5))
                if max_end > recv_dt_now:
                    cur_valid_start = recv_dt_now
                    cur_valid_max_end = max_end
                    cur_valid_has_quotes = bool(book.yes_bids or book.no_bids)

        def _degrade_book(cut_dt: datetime, reason: str, *, was_degraded_hint: bool | None = None) -> None:
            nonlocal active_sid_key, active_sid_cursor_reset, sequence_gap_events, market_had_gap
            _close_valid_interval_at(cut_dt)
            already_deg = book.degraded_gap_detected if was_degraded_hint is None else was_degraded_hint
            if not already_deg:
                sequence_gap_events += 1
                market_had_gap = True
            book.degraded_gap_detected = True
            book.gap_reason = reason
            active_sid_key = None
            active_sid_cursor_reset = False

        def _current_top_sig() -> tuple[Any, ...]:
            yb0 = book.best_bid_level("yes")
            nb0 = book.best_bid_level("no")
            return (
                yb0[0] if yb0 else None,
                yb0[1] if yb0 else None,
                nb0[0] if nb0 else None,
                nb0[1] if nb0 else None,
            )

        ob_iter = _iter_ordered_market_ob_events(ob_paths, diag_counters=diag_counters, include_adapter_meta=True)
        next_ob = next(ob_iter, None)

        first_market_dt = min(open_dt, next_ob[0]) if next_ob is not None else open_dt
        _drain_brti_incrementally_before(first_market_dt)

        def _sync_broker_fee_state(fee_confirmed: bool, fee_mult: Decimal) -> None:
            if fee_confirmed:
                if not benchmark_broker.fee_terms_confirmed or benchmark_broker.fee_multiplier != fee_mult:
                    benchmark_broker.set_fee_multiplier(fee_mult)
                for rt_i in runtimes:
                    for slot_i in rt_i.all_slots():
                        if not slot_i.broker.fee_terms_confirmed or slot_i.broker.fee_multiplier != fee_mult:
                            slot_i.broker.set_fee_multiplier(fee_mult)
            else:
                benchmark_broker.fee_terms_confirmed = False
                for rt_i in runtimes:
                    for slot_i in rt_i.all_slots():
                        slot_i.broker.fee_terms_confirmed = False

        def _resolve_fee_state(dec_dt: datetime, dec_sess: str, dec_mono: int) -> tuple[bool, Decimal]:
            nonlocal market_checked_fee, market_saw_unconfirmed_fee, market_saw_assumed_fee
            market_checked_fee = True
            eff_sess = dec_sess or active_ob_session_id
            conf, mult, verified_prov, same_tie, unclocked_fee = fee_timeline.resolve_at_full(
                dec_dt,
                mkt,
                session_id=eff_sess,
                monotonic_ns=dec_mono,
            )
            if same_tie:
                diag_counters["unresolved_fee_ties"] += 1
            if unclocked_fee:
                diag_counters["unverified_fee_transition_clocks"] += 1
            if not verified_prov:
                market_saw_assumed_fee = True
            if not conf:
                market_saw_unconfirmed_fee = True
            _sync_broker_fee_state(conf, mult)
            return conf, mult

        def _clear_pending_batch_force_all() -> None:
            for rt_c in runtimes:
                for slot_c in rt_c.all_slots():
                    slot_c.batch_pending_force = False

        def _reset_book_on_clear(cut_dt: datetime) -> None:
            nonlocal book, active_sid_key, active_sid_cursor_reset, active_book_clear_gen
            nonlocal prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq
            nonlocal open_batch_session_sid, market_had_unfinished_batch
            if open_batch_session_sid is not None:
                market_had_unfinished_batch = True
                open_batch_session_sid = None
                _clear_pending_batch_force_all()
            _close_valid_interval_at(cut_dt)
            book = OrderBookState(ticker=ticker)
            active_sid_key = None
            active_sid_cursor_reset = False
            active_book_clear_gen = None
            prev_valid_ob_dt = None
            prev_valid_ob_mono = 0
            prev_valid_ob_pseq = 0

        def _sync_sibling_discontinuity_until(
            cur_dt: datetime,
            cur_mono: int,
            cur_pseq: int,
            *,
            strict_before_max_dt: bool = False,
            ev_clear_gen: int | None = None,
            ev_session_id: str = "",
        ) -> None:
            nonlocal book, active_sid_key, active_sid_cursor_reset
            nonlocal open_batch_session_sid, market_had_unfinished_batch
            if prev_valid_ob_dt is not None and active_ob_session_id and cur_dt >= prev_valid_ob_dt:
                dc_dt = sub_seq_index.has_intervening_disconnect_clear(
                    session_id=active_ob_session_id,
                    prev_pos=(prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq),
                    cur_pos=(cur_dt, cur_mono, cur_pseq),
                    exclude_ticker=ticker,
                )
                if dc_dt is not None and not (strict_before_max_dt and dc_dt >= cur_dt):
                    _reset_book_on_clear(dc_dt)
                    return
                if (
                    not strict_before_max_dt
                    and ev_session_id == active_ob_session_id
                    and active_book_clear_gen is not None
                    and ev_clear_gen is not None
                    and ev_clear_gen != active_book_clear_gen
                ):
                    diag_counters["missing_subscription_control_evidence"] += 1
                    _reset_book_on_clear(cur_dt)
                    return
            if (
                book.degraded_gap_detected
                or active_sid_key is None
                or book.last_seq is None
                or prev_valid_ob_dt is None
                or cur_dt < prev_valid_ob_dt
            ):
                return
            had_sib_gap, _, sib_gap_dt, _, saw_reset = sub_seq_index.check_intervening_lifecycle(
                session_id=active_sid_key[0],
                sid=active_sid_key[1],
                exclude_ticker=ticker,
                prev_seq=book.last_seq,
                prev_pos=(prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq),
                cur_pos=(cur_dt, cur_mono, cur_pseq),
                strict_before_max_dt=strict_before_max_dt,
            )
            if saw_reset and open_batch_session_sid is not None:
                market_had_unfinished_batch = True
                open_batch_session_sid = None
                _clear_pending_batch_force_all()
            if had_sib_gap:
                _degrade_book(sib_gap_dt or cur_dt, "sibling_subscription_sequence_gap")

        def _process_brti_event(b_ev: _BrtiReceiptEvent) -> None:
            nonlocal bench_60s_recorded, bench_order_seq
            nonlocal open_batch_session_sid, market_had_unfinished_batch
            dec_dt = b_ev.recv_dt
            dec_utc = b_ev.recv_utc
            cross_sess_brti_mismatch = bool(
                active_ob_session_id
                and (not b_ev.from_sql_fallback)
                and b_ev.session_id != active_ob_session_id
            )
            if cross_sess_brti_mismatch:
                diag_counters["cross_session_book_brti_mismatches"] += 1
                return
            _append_brti_to_ring(b_ev)
            if open_batch_session_sid is not None and b_ev.session_id == open_batch_session_sid[0]:
                # Stage 1 and stage 2 are synchronous. A different connection
                # cannot deliver a receipt in the middle of a complete batch.
                market_had_unfinished_batch = True
                open_batch_session_sid = None
                _clear_pending_batch_force_all()
            if not b_ev.batch_eval_boundary:
                return
            _sync_sibling_discontinuity_until(
                dec_dt,
                b_ev.monotonic_ns,
                b_ev.adapter_proc_seq,
                ev_clear_gen=b_ev.l2_clear_gen,
                ev_session_id=b_ev.session_id,
            )
            if dec_dt >= close_dt:
                for rt_i in runtimes:
                    for slot_i in rt_i.all_slots():
                        slot_i.broker.expire_stale_orders(dec_utc)
                benchmark_broker.expire_stale_orders(dec_utc)
                return

            sec_to_close = (close_dt - dec_dt).total_seconds()
            sec_elapsed = max(0.0, (dec_dt - open_dt).total_seconds())
            book_usable_ws = (
                book.source_mode == "ws_stream"
                and book.is_usable
                and not book.crossed_book
                and book.invalid_levels_count == 0
            )
            if book_usable_ws:
                for rt_i in runtimes:
                    for slot_i in rt_i.all_slots():
                        slot_i.broker.expire_stale_orders(dec_utc)
                benchmark_broker.expire_stale_orders(dec_utc)
            book_age_s = StrategyCoordinator._effective_book_age_seconds(book, dec_dt) if book_usable_ws else float("inf")
            book_fresh_liquid = book_usable_ws and book_age_s <= 1.5 and bool(book.yes_bids or book.no_bids)
            fee_state_cache: tuple[bool, Decimal] | None = None

            def _lazy_brti_fee_state() -> tuple[bool, Decimal]:
                nonlocal fee_state_cache
                if fee_state_cache is None:
                    fee_state_cache = _resolve_fee_state(
                        dec_dt,
                        b_ev.session_id or active_ob_session_id,
                        b_ev.monotonic_ns,
                    )
                return fee_state_cache

            fv_box: list[dict[str, Any] | None] = []

            def _get_fv() -> dict[str, Any] | None:
                if not fv_box:
                    fv_box.append(
                        compute_settlement_fair_value(
                            ring=ring,
                            decision_utc=dec_utc,
                            close_time_utc=close_utc_str,
                            floor_strike=strike_val,
                            strike_type=strike_type,
                            round_digits=round_digits,
                        )
                        if ok_strike
                        else None
                    )
                return fv_box[0]

            if 0.0 < sec_to_close <= 600.0:
                fv_cal = _get_fv()
                if fv_cal is not None and fv_cal.get("eligible_data"):
                    sec_slot = int(math.ceil(sec_to_close))
                    if 1 <= sec_slot <= 600 and sec_slot not in seen_cal_seconds:
                        seen_cal_seconds.add(sec_slot)
                        p_y_lo = float(fv_cal["p_yes_lower"])
                        p_n_lo = float(fv_cal["p_no_lower"])
                        s_gap = float(fv_cal.get("signed_clearance_yes_usd") or 0.0)
                        fav = "no" if ((p_n_lo > p_y_lo) or (p_n_lo == p_y_lo and s_gap < 0.0)) else "yes"
                        fav_lo = float(fv_cal[f"p_{fav}_lower"])
                        fav_hi = float(fv_cal[f"p_{fav}_upper"])
                        fav_won = (fav == "yes" and outcome_yes) or (fav == "no" and not outcome_yes)
                        fav_asks = book.asks_ascending(fav) if book_fresh_liquid else ()
                        best_ask_f = float(fav_asks[0][0]) if fav_asks else None
                        for b_name, lo_b, hi_b in CALIBRATION_BUCKETS:
                            if lo_b <= fav_lo < hi_b:
                                b_rec = cal_buckets[b_name]
                                b_rec["observations"] += 1
                                b_rec["markets"].add(ticker)
                                b_rec["sum_p_lower"] += fav_lo
                                b_rec["sum_p_upper"] += fav_hi
                                if best_ask_f is not None:
                                    b_rec["sum_ask"] += best_ask_f
                                    b_rec["ask_count"] += 1
                                if fav_won:
                                    b_rec["wins"] += 1
                                break

                    if (
                        not bench_60s_recorded
                        and 55.0 <= sec_to_close <= 62.0
                        and book_fresh_liquid
                    ):
                        b_fee_conf, b_fee_mult = _lazy_brti_fee_state()
                        if b_fee_conf:
                            bench_60s_recorded = True
                            y_asks = book.asks_ascending("yes")
                            n_asks = book.asks_ascending("no")
                            cand_bench: list[tuple[Decimal, str, Sequence[tuple[Decimal, Decimal]]]] = []
                            if y_asks and y_asks[0][0] >= Decimal("0.50"):
                                cand_bench.append((y_asks[0][0], "yes", y_asks))
                            if n_asks and n_asks[0][0] >= Decimal("0.50"):
                                cand_bench.append((n_asks[0][0], "no", n_asks))
                            if cand_bench:
                                cand_bench.sort(key=lambda item: item[0], reverse=True)
                                _, b_side, b_asks = cand_bench[0]
                                fr_b = audit_entry_friction(
                                    side=b_side,
                                    asks_ascending=b_asks,
                                    bids_descending=book.bids_descending(b_side),
                                    contracts=Decimal("100"),
                                    price_ranges=mkt.get("price_ranges"),
                                    precision=prec_dec,
                                    multiplier=b_fee_mult,
                                    target_roi=None,
                                )
                                if fr_b["eligible_for_study_entry"]:
                                    c_usd = to_decimal(fr_b["committed_cash_C_usd"])
                                    fee_usd = to_decimal(fr_b["entry_quote"]["total_fee_usd"])
                                    b_won = (b_side == "yes" and outcome_yes) or (b_side == "no" and not outcome_yes)
                                    payout_usd = Decimal("100") if b_won else ZERO
                                    market_favorite_60s_benchmark["eligible_markets"] += 1
                                    if payout_usd - c_usd > ZERO:
                                        market_favorite_60s_benchmark["wins"] += 1
                                    market_favorite_60s_benchmark["total_net_pnl_usd"] += payout_usd - c_usd
                                    market_favorite_60s_benchmark["total_fees_usd"] += fee_usd

                                    if not benchmark_broker.fee_terms_confirmed or benchmark_broker.fee_multiplier != b_fee_mult:
                                        benchmark_broker.set_fee_multiplier(b_fee_mult)
                                    bench_order_seq += 1
                                    benchmark_broker.submit_order_intent(
                                        intent_id=f"bench_t60:{bench_order_seq}",
                                        episode_id=f"bench_t60:{ticker}:1",
                                        ticker=ticker,
                                        side=b_side,
                                        side_action="buy",
                                        quantity=Decimal("100"),
                                        submitted_at_utc=dec_utc,
                                        limit_price=Decimal(fr_b["entry_quote"]["worst_fill_price"]),
                                        reason="benchmark_t60_favorite_ioc",
                                        time_in_force="ioc",
                                        market_close_utc=close_utc_str,
                                        spec_hash="bench_t60",
                                    )

            # Match KalshiWebSocketAdapter._maybe_evaluate_live (force=True on BRTI when book is usable & uncrossed)
            b_tkr_dec: dict[str, Any] | None = None
            if b_ev.eval_schema_version == 2:
                if isinstance(b_ev.brti_eval_decisions, dict):
                    raw_td = b_ev.brti_eval_decisions.get(ticker)
                    if raw_td is not None:
                        if not isinstance(raw_td, dict):
                            diag_counters["malformed_eval_schedule_metadata"] += 1
                        else:
                            b_tkr_dec = raw_td
                            td_out = b_tkr_dec.get("outcome")
                            if type(td_out) is not str or td_out not in _VALID_EVAL_OUTCOMES:
                                diag_counters["malformed_eval_schedule_metadata"] += 1
                            elif td_out in ("inactive_market", "coalesced_skip", "unchanged_top_quote_skip", "not_scheduled"):
                                return
                            elif td_out == "eval_exception":
                                diag_counters["recorded_adapter_eval_exceptions"] += 1
                                if book_usable_ws:
                                    top_sig_ex = _current_top_sig()
                                    g_ex = b_tkr_dec.get("gate_ns")
                                    eff_g_ex = int(g_ex) if type(g_ex) is int and g_ex > 0 else b_ev.adapter_mono_ns
                                    for rt_ex in runtimes:
                                        for sl_ex in rt_ex.all_slots():
                                            sl_ex.last_top_sig = top_sig_ex
                                            sl_ex.last_eval_dt = dec_dt
                                            if eff_g_ex is not None:
                                                sl_ex.last_eval_mono_ns = eff_g_ex
                                return
                            elif td_out in ("degraded_or_unusable_skip", "degraded_post_batch_skip", "inactive_ticker"):
                                if book_usable_ws:
                                    diag_counters["contradictory_eval_schedule_metadata"] += 1
                                return
                            elif td_out != "evaluated":
                                return
                            elif td_out == "evaluated" and not book_usable_ws:
                                diag_counters["contradictory_eval_schedule_metadata"] += 1
                    elif book_usable_ws:
                        diag_counters["contradictory_eval_schedule_metadata"] += 1
                        return
                elif book_usable_ws and b_ev.eval_completed_mono_ns is None:
                    diag_counters["incomplete_eval_schedule_metadata"] += 1

            if not book_usable_ws:
                return
            fee_confirmed, fee_mult = _lazy_brti_fee_state()
            if b_ev.eval_schema_version == 2:
                if b_ev.eval_completed_mono_ns is None:
                    diag_counters["incomplete_eval_schedule_metadata"] += 1
                if b_tkr_dec is not None and b_tkr_dec.get("outcome") == "evaluated":
                    td_done = b_tkr_dec.get("completed_ns")
                    td_gate = b_tkr_dec.get("gate_ns")
                    if (
                        type(td_gate) is not int
                        or td_gate <= 0
                        or type(td_done) is not int
                        or td_done < td_gate
                        or (b_ev.adapter_mono_ns is not None and td_gate < b_ev.adapter_mono_ns)
                    ):
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                    td_fc = b_tkr_dec.get("fee_confirmed")
                    td_fm = b_tkr_dec.get("fee_multiplier")
                    if type(td_fc) is not bool or type(td_fm) is not str:
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                    else:
                        try:
                            td_fm_dec = to_decimal(td_fm)
                            if not td_fm_dec.is_finite() or td_fm_dec <= ZERO:
                                raise ValueError("non-positive brti fee_multiplier")
                            if td_fc != bool(fee_confirmed) or (fee_confirmed and td_fm_dec != fee_mult):
                                diag_counters["contradictory_recorded_eval_fee_terms"] += 1
                        except (ArithmeticError, TypeError, ValueError):
                            diag_counters["malformed_eval_schedule_metadata"] += 1
            top_sig = _current_top_sig()
            friction_cache: dict[tuple[str, Decimal], dict[str, Any]] = {}
            for rt_i in runtimes:
                for slot_i in rt_i.all_slots():
                    slot_i.last_top_sig = top_sig
                    slot_i.last_eval_dt = dec_dt
                    td_done_i = (
                        int(b_tkr_dec["completed_ns"])
                        if isinstance(b_tkr_dec, dict) and type(b_tkr_dec.get("completed_ns")) is int and b_tkr_dec["completed_ns"] > 0
                        else b_ev.eval_completed_mono_ns
                    )
                    done_b_mono = (
                        td_done_i
                        if td_done_i is not None
                        else b_ev.adapter_mono_ns
                    )
                    if done_b_mono is not None:
                        slot_i.last_eval_mono_ns = done_b_mono
                    _evaluate_single_slot_tick(
                        rt=rt_i,
                        slot=slot_i,
                        market_meta=mkt,
                        book=book,
                        decision_utc=dec_utc,
                        seconds_to_close=sec_to_close,
                        seconds_elapsed=sec_elapsed,
                        book_age_s=book_age_s,
                        get_fv_info=_get_fv,
                        friction_cache=friction_cache,
                        fee_confirmed=fee_confirmed,
                        fee_mult=fee_mult,
                        balance_precision=prec_dec,
                    )

        def _process_ob_event(
            ob_dt: datetime,
            ob_utc: str,
            ob_sess: str,
            ob_mono: int,
            ws_msg: dict[str, Any],
            backward_flag: bool,
            batch_boundary: bool | None,
            ob_proc_seq: int = 0,
            ob_adapter_mono_ns: int | None = None,
            ob_eval_completed_mono_ns: int | None = None,
            ob_batch_post_degraded: bool = False,
            ob_extra_meta: dict[str, Any] | None = None,
        ) -> None:
            nonlocal active_sid_key, active_sid_cursor_reset, active_ob_session_id, active_book_clear_gen
            nonlocal prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq
            nonlocal last_l2_batch_boundary, open_batch_session_sid, market_had_unfinished_batch
            nonlocal market_had_ws_book, total_ws_book_messages
            nonlocal any_l2_missing_batch_marker, any_l2_with_batch_marker, book

            xmeta = ob_extra_meta or {}
            ob_src_path = xmeta.get("src_path")
            ob_phys_line = xmeta.get("phys_line")
            ob_eval_gate_mono_ns: int | None = xmeta.get("eval_gate_mono_ns")
            ob_eval_schema_ver: int | None = xmeta.get("eval_schema_version")
            ob_eval_outcome: str | None = xmeta.get("eval_outcome")
            ob_ticker_active: bool | None = xmeta.get("ticker_active")
            ob_sid_seq_rejected = bool(xmeta.get("sid_seq_rejected") is True)
            ob_eval_fee_conf: bool | None = xmeta.get("eval_fee_confirmed")
            ob_eval_fee_mult: str | None = xmeta.get("eval_fee_multiplier")
            ob_eval_fee_mult_malformed = bool(xmeta.get("eval_fee_multiplier_malformed") is True)
            ob_l2_clear_gen: int | None = xmeta.get("l2_clear_gen")
            ob_l2_batch_id: int | None = xmeta.get("l2_batch_id")

            def _count_bad_ob_line() -> None:
                if isinstance(ob_src_path, Path) and type(ob_phys_line) is int:
                    _record_unique_damaged_line(diag_counters, "malformed_ob_frames", ob_src_path, ob_phys_line)
                else:
                    diag_counters["malformed_ob_frames"] += 1

            def _clear_pending_batch_force() -> None:
                _clear_pending_batch_force_all()

            def _check_early_exit_schedule_contradiction(*, is_seq_gap: bool = False) -> None:
                if ob_eval_schema_ver != 2:
                    return
                if batch_boundary is not True:
                    # An accepted delta can be followed by a repairing snapshot in
                    # this very batch. Its lost SID acknowledgment still matters.
                    if is_seq_gap and not ob_sid_seq_rejected and ob_ticker_active and not ob_batch_post_degraded:
                        diag_counters["missing_subscription_control_evidence"] += 1
                    return
                if ob_eval_outcome is None:
                    diag_counters["incomplete_eval_schedule_metadata"] += 1
                    return
                if is_seq_gap and not ob_sid_seq_rejected and ob_eval_outcome in (
                    "evaluated",
                    "coalesced_skip",
                    "unchanged_top_quote_skip",
                    "inactive_market",
                    "eval_exception",
                ):
                    diag_counters["missing_subscription_control_evidence"] += 1
                elif ob_eval_outcome in ("evaluated", "coalesced_skip", "unchanged_top_quote_skip"):
                    diag_counters["contradictory_eval_schedule_metadata"] += 1

            was_deg_before = book.degraded_gap_detected
            if ws_msg.get("type") == "_malformed_raw_line":
                if open_batch_session_sid is not None:
                    market_had_unfinished_batch = True
                    open_batch_session_sid = None
                _clear_pending_batch_force()
                _degrade_book(ob_dt, "malformed_raw_jsonl_line", was_degraded_hint=was_deg_before)
                return

            total_ws_book_messages += 1
            raw_sid_pre = ws_msg.get("sid")
            cur_sid_norm = raw_sid_pre if type(raw_sid_pre) is int else None
            if ob_eval_schema_ver == 2 and ob_l2_batch_id is not None:
                previous_id = last_batch_by_session.get(ob_sess, 0)
                continuing = open_batch_session_sid == (ob_sess, cur_sid_norm, ob_l2_batch_id)
                if ob_l2_batch_id < previous_id or (ob_l2_batch_id == previous_id and not continuing):
                    diag_counters["contradictory_eval_schedule_metadata"] += 1
                if batch_boundary is False and (
                    ob_eval_outcome not in (None, "batch_interrupted")
                    or ob_eval_gate_mono_ns is not None or ob_eval_completed_mono_ns is not None
                ):
                    diag_counters["contradictory_eval_schedule_metadata"] += 1
                last_batch_by_session[ob_sess] = ob_l2_batch_id
            if open_batch_session_sid is not None:
                prev_b_sess, prev_b_sid, prev_b_id = open_batch_session_sid
                if (
                    (ob_sess, cur_sid_norm) != (prev_b_sess, prev_b_sid)
                    or (prev_b_id is not None and ob_l2_batch_id is not None and ob_l2_batch_id != prev_b_id)
                ):
                    market_had_unfinished_batch = True
                    _clear_pending_batch_force()
            open_batch_session_sid = (ob_sess, cur_sid_norm, ob_l2_batch_id) if batch_boundary is False else None
            if ob_eval_outcome == "batch_interrupted":
                market_had_unfinished_batch = True
                open_batch_session_sid = None
                if batch_boundary is not False:
                    diag_counters["contradictory_eval_schedule_metadata"] += 1

            last_l2_batch_boundary = batch_boundary
            if batch_boundary is None:
                any_l2_missing_batch_marker = True
            else:
                any_l2_with_batch_marker = True

            if ob_sess:
                if active_ob_session_id != ob_sess:
                    _hydrate_ring_for_session(ob_sess, ob_dt)
                if active_ob_session_id and ob_sess != active_ob_session_id:
                    _close_valid_interval_at(ob_dt)
                    active_sid_key = None
                    active_sid_cursor_reset = False
                    active_book_clear_gen = None
                    prev_valid_ob_dt = None
                    prev_valid_ob_mono = 0
                    prev_valid_ob_pseq = 0
                    book = OrderBookState(ticker=ticker)
                    was_deg_before = False
                active_ob_session_id = ob_sess

            if backward_flag:
                _check_early_exit_schedule_contradiction()
                _clear_pending_batch_force()
                _degrade_book(ob_dt, "backward_raw_receipt_order", was_degraded_hint=was_deg_before)
                return

            m_type = str(ws_msg.get("type") or "")
            msg_body = ws_msg.get("msg")
            raw_sid = ws_msg.get("sid")
            raw_seq = ws_msg.get("seq")
            if (
                not isinstance(msg_body, dict)
                or str(msg_body.get("market_ticker") or "") != ticker
                or type(raw_sid) is not int
                or raw_sid < 1
                or type(raw_seq) is not int
                or raw_seq < 1
                or not _validate_ws_frame_numerics(ws_msg, msg_body, m_type)
                or not _is_valid_sibling_l2_frame(ws_msg, ticker, ob_utc)
            ):
                _count_bad_ob_line()
                _check_early_exit_schedule_contradiction()
                _clear_pending_batch_force()
                _degrade_book(ob_dt, "malformed_or_mismatched_orderbook_frame", was_degraded_hint=was_deg_before)
                return

            if ob_eval_schema_ver == 2 and batch_boundary is True:
                if ob_ticker_active is False and ob_eval_outcome not in ("inactive_ticker", "sid_seq_rejected", None):
                    diag_counters["contradictory_eval_schedule_metadata"] += 1
                elif ob_ticker_active is True and ob_eval_outcome == "inactive_ticker":
                    diag_counters["contradictory_eval_schedule_metadata"] += 1

            if ob_ticker_active is False:
                _clear_pending_batch_force()
                return
            if ob_ticker_active is None and ob_eval_outcome == "inactive_ticker":
                _clear_pending_batch_force()
                return

            sid_key = (ob_sess, raw_sid)
            is_snapshot = m_type == "orderbook_snapshot"

            if is_snapshot:
                _sync_sibling_discontinuity_until(
                    ob_dt,
                    ob_mono,
                    ob_proc_seq,
                    ev_clear_gen=ob_l2_clear_gen,
                    ev_session_id=ob_sess,
                )
                was_deg_before = book.degraded_gap_detected
                book.apply_ws_snapshot(msg_body, seq=raw_seq, received_at_utc=ob_utc, envelope=ws_msg)
                active_sid_key = sid_key
                active_sid_cursor_reset = False
                active_book_clear_gen = ob_l2_clear_gen
                prev_valid_ob_dt = ob_dt
                prev_valid_ob_mono = ob_mono
                prev_valid_ob_pseq = ob_proc_seq
                if open_dt <= ob_dt < close_dt and book.is_usable and not book.crossed_book and book.invalid_levels_count == 0:
                    market_had_ws_book = True
                _open_valid_interval_from_book(ob_dt)
            elif m_type == "orderbook_delta":
                if prev_valid_ob_dt is not None and active_ob_session_id and ob_dt >= prev_valid_ob_dt:
                    dc_dt = sub_seq_index.has_intervening_disconnect_clear(
                        session_id=active_ob_session_id,
                        prev_pos=(prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq),
                        cur_pos=(ob_dt, ob_mono, ob_proc_seq),
                        exclude_ticker=ticker,
                    )
                    if dc_dt is not None:
                        _reset_book_on_clear(dc_dt)
                        was_deg_before = False
                    elif (
                        ob_sess == active_ob_session_id
                        and active_book_clear_gen is not None
                        and ob_l2_clear_gen is not None
                        and ob_l2_clear_gen != active_book_clear_gen
                    ):
                        diag_counters["missing_subscription_control_evidence"] += 1
                        _reset_book_on_clear(ob_dt)
                        was_deg_before = False
                orig_book_last_seq = book.last_seq
                had_intervening_sid_advance = False
                # Check if any sibling frame on `(ob_sess, raw_sid)` between `prev_valid_ob` and this delta caused a subscription gap
                if (
                    not was_deg_before
                    and active_sid_key is not None
                    and sid_key == active_sid_key
                    and book.last_seq is not None
                    and prev_valid_ob_dt is not None
                ):
                    had_sib_gap, sib_latest_seq, sib_gap_dt, sib_cursor_reset, saw_reset_d = sub_seq_index.check_intervening_lifecycle(
                        session_id=ob_sess,
                        sid=raw_sid,
                        exclude_ticker=ticker,
                        prev_seq=book.last_seq,
                        prev_pos=(prev_valid_ob_dt, prev_valid_ob_mono, prev_valid_ob_pseq),
                        cur_pos=(ob_dt, ob_mono, ob_proc_seq),
                    )
                    if saw_reset_d and open_batch_session_sid is not None:
                        market_had_unfinished_batch = True
                    active_sid_cursor_reset = sib_cursor_reset
                    if had_sib_gap:
                        _check_early_exit_schedule_contradiction(is_seq_gap=True)
                        _clear_pending_batch_force()
                        _degrade_book(sib_gap_dt or ob_dt, "sibling_subscription_sequence_gap", was_degraded_hint=was_deg_before)
                        return
                    if not active_sid_cursor_reset:
                        book.last_seq = sib_latest_seq
                        had_intervening_sid_advance = True
                if active_sid_cursor_reset:
                    _check_early_exit_schedule_contradiction(is_seq_gap=True)
                    _clear_pending_batch_force()
                    _degrade_book(ob_dt, "delta_after_subscribed_cursor_reset", was_degraded_hint=was_deg_before)
                    return
                natural_seq_gap = (
                    was_deg_before
                    or active_sid_key is None
                    or sid_key != active_sid_key
                    or book.last_seq is None
                    or raw_seq != book.last_seq + 1
                )
                if had_intervening_sid_advance:
                    book.last_seq = orig_book_last_seq
                if ob_sid_seq_rejected:
                    if not natural_seq_gap:
                        diag_counters["missing_subscription_control_evidence"] += 1
                    _clear_pending_batch_force()
                    _degrade_book(ob_dt, "recorded_sid_sequence_rejection", was_degraded_hint=was_deg_before)
                    return
                if natural_seq_gap:
                    _check_early_exit_schedule_contradiction(is_seq_gap=True)
                    _clear_pending_batch_force()
                    _degrade_book(ob_dt, "non_contiguous_or_changed_sid_delta", was_degraded_hint=was_deg_before)
                    return
                try:
                    applied = book.apply_ws_delta(
                        msg_body,
                        seq=raw_seq,
                        received_at_utc=ob_utc,
                        enforce_book_seq=not had_intervening_sid_advance,
                        envelope=ws_msg,
                    )
                except (ArithmeticError, KeyError, TypeError, ValueError, OSError):
                    _count_bad_ob_line()
                    _check_early_exit_schedule_contradiction()
                    _clear_pending_batch_force()
                    _degrade_book(ob_dt, "malformed_orderbook_delta_payload", was_degraded_hint=was_deg_before)
                    return
                if not applied or book.invalid_levels_count > 0:
                    gap_r = book.gap_reason or "orderbook_delta_apply_failed"
                    if not gap_r.startswith(("non_monotonic_sid_seq_", "sequence_gap_")):
                        _count_bad_ob_line()
                    _check_early_exit_schedule_contradiction()
                    _clear_pending_batch_force()
                    _degrade_book(
                        ob_dt,
                        gap_r,
                        was_degraded_hint=was_deg_before,
                    )
                    return
                prev_valid_ob_dt = ob_dt
                prev_valid_ob_mono = ob_mono
                prev_valid_ob_pseq = ob_proc_seq
                active_book_clear_gen = ob_l2_clear_gen
                if open_dt <= ob_dt < close_dt and book.is_usable and not book.crossed_book and book.invalid_levels_count == 0:
                    market_had_ws_book = True
                _open_valid_interval_from_book(ob_dt)
            else:
                return

            if ob_dt >= close_dt:
                _clear_pending_batch_force()
                for rt_i in runtimes:
                    for slot_i in rt_i.all_slots():
                        slot_i.broker.expire_stale_orders(ob_utc)
                benchmark_broker.expire_stale_orders(ob_utc)
                return

            fee_confirmed, fee_mult = _resolve_fee_state(ob_dt, ob_sess, ob_mono)
            if ob_eval_schema_ver == 2 and batch_boundary is True:
                if ob_eval_outcome in ("degraded_post_batch_skip", "degraded_or_unusable_skip") and not ob_batch_post_degraded:
                    if not (ob_eval_outcome == "degraded_or_unusable_skip" and (not book.is_usable or book.crossed_book)):
                        ob_batch_post_degraded = True
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                elif ob_eval_outcome == "evaluated":
                    if ob_eval_completed_mono_ns is None or ob_eval_gate_mono_ns is None:
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                    if ob_eval_fee_conf is None or (ob_eval_fee_mult is None and not ob_eval_fee_mult_malformed):
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                    if ob_eval_fee_conf is not None:
                        if bool(ob_eval_fee_conf) != bool(fee_confirmed) or (
                            fee_confirmed and ob_eval_fee_mult is not None and to_decimal(ob_eval_fee_mult) != fee_mult
                        ):
                            diag_counters["contradictory_recorded_eval_fee_terms"] += 1
                elif ob_eval_outcome in ("coalesced_skip", "unchanged_top_quote_skip"):
                    if ob_eval_gate_mono_ns is None or ob_eval_completed_mono_ns is not None:
                        diag_counters["incomplete_eval_schedule_metadata"] += 1
                elif ob_eval_outcome == "eval_exception":
                    diag_counters["recorded_adapter_eval_exceptions"] += 1
                elif ob_eval_outcome == "sid_seq_rejected" and not ob_sid_seq_rejected:
                    diag_counters["contradictory_eval_schedule_metadata"] += 1
                elif ob_eval_outcome is None:
                    diag_counters["incomplete_eval_schedule_metadata"] += 1

            sec_to_close = (close_dt - ob_dt).total_seconds()
            sec_elapsed = max(0.0, (ob_dt - open_dt).total_seconds())
            book_usable_now = book.is_usable and not book.crossed_book and book.invalid_levels_count == 0
            book_age_s = StrategyCoordinator._effective_book_age_seconds(book, ob_dt) if book_usable_now else float("inf")

            benchmark_broker.expire_stale_orders(ob_utc)
            if benchmark_broker.has_active_orders and book_usable_now and book_age_s <= 1.5:
                benchmark_broker.on_book_arrival(book, ob_utc)

            top_sig = _current_top_sig() if book_usable_now else ()
            fv_box: list[dict[str, Any] | None] = []

            def _get_fv() -> dict[str, Any] | None:
                if not fv_box:
                    fv_box.append(
                        compute_settlement_fair_value(
                            ring=ring,
                            decision_utc=ob_utc,
                            close_time_utc=close_utc_str,
                            floor_strike=strike_val,
                            strike_type=strike_type,
                            round_digits=round_digits,
                        )
                        if ok_strike
                        else None
                    )
                return fv_box[0]

            friction_cache: dict[tuple[str, Decimal], dict[str, Any]] = {}
            defer_batch_eval = batch_boundary is False

            # Execute arrivals & schedule evaluation INDEPENDENTLY per slot (zero cross-arm or cross-size coupling!)
            post_batch_degraded_now = False
            for rt_i in runtimes:
                for slot_i in rt_i.all_slots():
                    slot_i.broker.expire_stale_orders(ob_utc)
                    slot_filled = False
                    if (
                        slot_i.broker.has_active_orders
                        and book_usable_now
                        and book_age_s <= rt_i.arm.max_book_age_seconds
                    ):
                        evts = slot_i.broker.on_book_arrival(book, ob_utc)
                        if evts:
                            slot_filled = True
                            slot_i.refresh_harm_stop(harm_limit)

                    if ob_eval_outcome == "batch_interrupted":
                        slot_i.batch_pending_force = False
                        continue
                    if ob_batch_post_degraded:
                        post_batch_degraded_now = True
                        slot_i.batch_pending_force = False
                        continue

                    if is_snapshot or slot_filled:
                        slot_i.batch_pending_force = True

                    if defer_batch_eval:
                        continue

                    force_now = slot_i.batch_pending_force
                    slot_i.batch_pending_force = False

                    if not book_usable_now:
                        continue

                    if ob_eval_outcome == "inactive_market" and ob_eval_schema_ver == 2:
                        continue

                    if ob_eval_outcome == "eval_exception" and ob_eval_schema_ver == 2:
                        slot_i.last_top_sig = top_sig
                        slot_i.last_eval_dt = ob_dt
                        g_ex_ob = ob_eval_gate_mono_ns if ob_eval_gate_mono_ns is not None else ob_adapter_mono_ns
                        if g_ex_ob is not None:
                            slot_i.last_eval_mono_ns = g_ex_ob
                        continue

                    if force_now:
                        should_eval = True
                    else:
                        gate_mono_ns = (
                            ob_eval_gate_mono_ns
                            if ob_eval_gate_mono_ns is not None
                            else ob_adapter_mono_ns
                        )
                        if gate_mono_ns is not None and slot_i.last_eval_mono_ns is not None:
                            within_coalesce = (gate_mono_ns - slot_i.last_eval_mono_ns) < (
                                eval_min_interval_ms * 1_000_000
                            )
                        else:
                            if slot_i is ctrl_ref_slot:
                                diag_counters["missing_unforced_coalesce_clocks"] += 1
                            within_coalesce = (
                                slot_i.last_eval_dt is not None and (ob_dt - slot_i.last_eval_dt) < min_eval_delta
                            )
                        if within_coalesce:
                            should_eval = False
                        elif top_sig == slot_i.last_top_sig and not slot_i.broker.has_active_orders:
                            should_eval = False
                        else:
                            should_eval = True

                    if (
                        slot_i is ctrl_ref_slot
                        and ob_eval_schema_ver == 2
                        and ob_eval_outcome in ("evaluated", "coalesced_skip", "unchanged_top_quote_skip")
                        and (execution_latency_ms, haircut_dec, eval_min_interval_ms, prec_dec)
                        == (250, ONE, 250, Decimal("0.0001"))
                        and should_eval != (ob_eval_outcome == "evaluated")
                    ):
                        diag_counters["incomplete_eval_schedule_metadata"] += 1

                    if should_eval:
                        slot_i.last_top_sig = top_sig
                        slot_i.last_eval_dt = ob_dt
                        done_ob_mono = (
                            ob_eval_completed_mono_ns
                            if ob_eval_completed_mono_ns is not None
                            else (ob_eval_gate_mono_ns if ob_eval_gate_mono_ns is not None else ob_adapter_mono_ns)
                        )
                        if done_ob_mono is not None:
                            slot_i.last_eval_mono_ns = done_ob_mono
                        _evaluate_single_slot_tick(
                            rt=rt_i,
                            slot=slot_i,
                            market_meta=mkt,
                            book=book,
                            decision_utc=ob_utc,
                            seconds_to_close=sec_to_close,
                            seconds_elapsed=sec_elapsed,
                            book_age_s=book_age_s,
                            get_fv_info=_get_fv,
                            friction_cache=friction_cache,
                            fee_confirmed=fee_confirmed,
                            fee_mult=fee_mult,
                            balance_precision=prec_dec,
                        )
            if post_batch_degraded_now:
                _degrade_book(ob_dt, "same_batch_sibling_subscription_gap")

        # Merge BRTI and Orderbook WS events up to close_dt using adapter_proc_seq when shared-session markers exist
        # and complete UTC tie-group resolution across streams.
        _peek_or_buffer_brti_until(min(close_dt, next_ob[0] + timedelta(seconds=2)) if next_ob is not None else close_dt)
        while True:
            if next_ob is not None:
                _peek_or_buffer_brti_until(min(close_dt, next_ob[0] + timedelta(seconds=2)))
            else:
                _peek_or_buffer_brti_until(close_dt)

            has_brti = bool(brti_buf) and brti_buf[0].recv_dt <= close_dt
            has_ob = next_ob is not None and next_ob[0] <= close_dt
            if not has_brti and not has_ob:
                break

            # Exact same-session adapter processing sequence (when BRTI ran between queued L2 receipts!)
            if has_brti and has_ob:
                assert next_ob is not None
                b_head = brti_buf[0]
                (
                    ob_dt_h,
                    ob_utc_h,
                    ob_sess_h,
                    ob_mono_h,
                    ws_msg_h,
                    back_h,
                    bnd_h,
                    ob_pseq_h,
                    ob_amono_h,
                    ob_edone_h,
                    ob_pdeg_h,
                    ob_xmeta_h,
                ) = next_ob
                if (
                    b_head.session_id
                    and b_head.session_id == ob_sess_h
                    and b_head.adapter_proc_seq > 0
                    and ob_pseq_h > 0
                ):
                    if b_head.adapter_proc_seq < ob_pseq_h:
                        _process_brti_event(brti_buf.popleft())
                        continue
                    next_ob = next(ob_iter, None)
                    _process_ob_event(
                        ob_dt_h,
                        ob_utc_h,
                        ob_sess_h,
                        ob_mono_h,
                        ws_msg_h,
                        back_h,
                        bnd_h,
                        ob_pseq_h,
                        ob_amono_h,
                        ob_edone_h,
                        ob_pdeg_h,
                        ob_xmeta_h,
                    )
                    continue
                if (
                    b_head.session_id
                    and b_head.session_id == ob_sess_h
                    and b_head.monotonic_ns > 0
                    and ob_mono_h > 0
                    and b_head.recv_dt != ob_dt_h
                    and ((b_head.recv_dt < ob_dt_h) != (b_head.monotonic_ns < ob_mono_h))
                ):
                    diag_counters["cross_stream_processing_inversions"] += 1

            if has_brti and not has_ob:
                t_cur = brti_buf[0].recv_dt
            elif has_ob and not has_brti:
                assert next_ob is not None
                t_cur = next_ob[0]
            else:
                assert next_ob is not None
                t_cur = min(brti_buf[0].recv_dt, next_ob[0])

            # Fast path when no cross-stream tie exists at t_cur
            brti_ties = bool(brti_buf) and brti_buf[0].recv_dt == t_cur
            ob_ties = next_ob is not None and next_ob[0] == t_cur
            if brti_ties and not ob_ties:
                b_ev = brti_buf.popleft()
                _process_brti_event(b_ev)
                continue
            if ob_ties and not brti_ties:
                assert next_ob is not None
                (
                    ob_dt,
                    ob_utc,
                    ob_sess,
                    ob_mono,
                    ws_msg,
                    backward_flag,
                    batch_bnd,
                    ob_pseq,
                    ob_amono,
                    ob_edone,
                    ob_pdeg,
                    ob_xmeta,
                ) = next_ob
                next_ob = next(ob_iter, None)
                _process_ob_event(
                    ob_dt,
                    ob_utc,
                    ob_sess,
                    ob_mono,
                    ws_msg,
                    backward_flag,
                    batch_bnd,
                    ob_pseq,
                    ob_amono,
                    ob_edone,
                    ob_pdeg,
                    ob_xmeta,
                )
                continue

            # Exact UTC timestamp tie across BRTI and OB: resolve complete tie group topologically using ONLY
            # homogeneous clocks (never comparing adapter_proc_seq against nanosecond monotonic_ns!)
            _peek_or_buffer_brti_until(t_cur)
            tied_b: list[_BrtiReceiptEvent] = []
            tied_o: list[Any] = []
            while brti_buf and brti_buf[0].recv_dt == t_cur:
                tied_b.append(brti_buf.popleft())
            while next_ob is not None and next_ob[0] == t_cur:
                tied_o.append(next_ob)
                next_ob = next(ob_iter, None)

            use_tie_pseq = all(b_i.adapter_proc_seq > 0 for b_i in tied_b) and all(o_i[7] > 0 for o_i in tied_o)
            tie_in: list[tuple[str, str, int, int, int, Any]] = []
            brti_sessions_at_tie: set[str] = set()
            ob_sessions_at_tie: set[str] = set()
            any_missing_mono = False

            for b_local_ord, b_ev in enumerate(tied_b, 1):
                brti_sessions_at_tie.add(b_ev.session_id)
                eff_b_mono = b_ev.adapter_proc_seq if use_tie_pseq else b_ev.monotonic_ns
                if not b_ev.session_id or eff_b_mono <= 0:
                    any_missing_mono = True
                tie_in.append(("brti", b_ev.session_id, eff_b_mono, 0, b_local_ord, b_ev))

            for o_local_ord, ob_item in enumerate(tied_o, 1):
                _, _, ob_sess, ob_mono, _, _, _, ob_pseq, _, _, _, _ = ob_item
                ob_sessions_at_tie.add(ob_sess)
                eff_o_mono = ob_pseq if use_tie_pseq else ob_mono
                if not ob_sess or eff_o_mono <= 0:
                    any_missing_mono = True
                tie_in.append(("ob", ob_sess, eff_o_mono, 1, o_local_ord, ob_item))

            all_tie_sessions = brti_sessions_at_tie | ob_sessions_at_tie
            if any_missing_mono or len(all_tie_sessions) > 1:
                diag_counters["cross_session_timestamp_ties"] += 1

            for kind, payload in _resolve_tie_group_order(tie_in):
                if kind == "brti":
                    _process_brti_event(payload)
                else:
                    (
                        ob_dt,
                        ob_utc,
                        ob_sess,
                        ob_mono,
                        ws_msg,
                        backward_flag,
                        batch_bnd,
                        ob_pseq,
                        ob_amono,
                        ob_edone,
                        ob_pdeg,
                        ob_xmeta,
                    ) = payload
                    _process_ob_event(
                        ob_dt,
                        ob_utc,
                        ob_sess,
                        ob_mono,
                        ws_msg,
                        backward_flag,
                        batch_bnd,
                        ob_pseq,
                        ob_amono,
                        ob_edone,
                        ob_pdeg,
                        ob_xmeta,
                    )

        # Check for any trailing subscription discontinuity on `(active_sid_key)` strictly inside `[prev_valid_ob_dt, close_dt)`
        if prev_valid_ob_dt is not None and prev_valid_ob_dt < close_dt:
            _sync_sibling_discontinuity_until(close_dt, 0, 0, strict_before_max_dt=True)

        _close_valid_interval_at(close_dt)
        final_60s_unusable_or_stale_feed_seconds += max(0.0, 60.0 - min(60.0, fresh_feed_60s))
        final_60s_unusable_or_stale_seconds += max(0.0, 60.0 - min(60.0, fresh_liquid_60s))

        ctrl_orders_after = len(ctrl_ref_slot.broker.orders) if ctrl_ref_slot is not None else 0
        ctrl_submitted_any = ctrl_orders_after > ctrl_orders_before
        if market_had_ws_book:
            markets_with_ws_books += 1
        if market_had_gap:
            markets_with_sequence_gaps += 1
        if not market_checked_fee:
            markets_without_fee_evidence += 1
        if last_l2_batch_boundary is False or market_had_unfinished_batch:
            markets_with_incomplete_batch += 1
        if market_saw_assumed_fee:
            markets_assumed_fee += 1
        if market_saw_unconfirmed_fee and not ctrl_submitted_any:
            markets_unconfirmed_fee += 1

        # Settle open paper positions at $0 settlement fee strictly BEFORE any post-close settlement audit peek
        for rt_i in runtimes:
            for slot_i in rt_i.all_slots():
                slot_i.broker.expire_stale_orders(close_utc_str)
                slot_i.broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=close_utc_str)
                slot_i.refresh_harm_stop(harm_limit)
        benchmark_broker.expire_stale_orders(close_utc_str)
        benchmark_broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=close_utc_str)

        # Causal slots known by close_dt vs separate post-close T+5s settlement audit
        close_ms = int(round(close_dt.timestamp() * 1000.0))
        win_start_ms = close_ms - 60_000
        causal_ticks_now = ring.causal_ticks_as_of(close_utc_str)
        if any(open_dt <= t.received_dt < close_dt for t in causal_ticks_now):
            markets_with_brti_coverage += 1
        else:
            markets_missing_brti_tickers.append(ticker)
        causal_slot_map: dict[int, float] = {}
        for t in causal_ticks_now:
            if win_start_ms <= t.source_ts_ms < close_ms:
                s_idx = int((t.source_ts_ms - win_start_ms) // 1000)
                if 0 <= s_idx < 60:
                    causal_slot_map[s_idx] = t.value
        if len(causal_slot_map) == 60:
            markets_with_complete_60s_causal += 1
        final_60s_missing_brti_slots += max(0, 60 - len(causal_slot_map))

        audit_slot_map = dict(causal_slot_map)
        audit_cutoff = close_dt + timedelta(seconds=5)
        _peek_or_buffer_brti_until(audit_cutoff)
        for late_ev in brti_buf:
            if late_ev.recv_dt > audit_cutoff:
                break
            if win_start_ms <= late_ev.source_ts_ms < close_ms:
                s_idx = int((late_ev.source_ts_ms - win_start_ms) // 1000)
                if 0 <= s_idx < 60 and s_idx not in audit_slot_map:
                    audit_slot_map[s_idx] = float(late_ev.value)

        if len(audit_slot_map) == 60:
            markets_with_complete_60s_brti += 1
            raw_exp = mkt.get("expiration_value_text") or mkt.get("expiration_value")
            if raw_exp is not None and str(raw_exp).strip() != "":
                cleaned_exp = str(raw_exp).replace("$", "").replace(",", "").strip()
                quantum_dec = Decimal(10) ** (-int(round_digits if ok_strike else 2))
                try:
                    exp_dec = Decimal(cleaned_exp).quantize(quantum_dec, rounding=ROUND_HALF_UP)
                    recon_dec = (
                        sum((Decimal(str(v)) for v in audit_slot_map.values()), ZERO) / Decimal(60)
                    ).quantize(quantum_dec, rounding=ROUND_HALF_UP)
                    settlement_compared += 1
                    if exp_dec == recon_dec:
                        settlement_exact_matches += 1
                except InvalidOperation:
                    pass

    calibration_out: dict[str, Any] = {}
    for b_name, _, _ in CALIBRATION_BUCKETS:
        b_rec = cal_buckets[b_name]
        n_obs = int(b_rec["observations"])
        mean_lo = (b_rec["sum_p_lower"] / n_obs) if n_obs > 0 else None
        mean_hi = (b_rec["sum_p_upper"] / n_obs) if n_obs > 0 else None
        win_rate = (b_rec["wins"] / n_obs) if n_obs > 0 else None
        mean_ask = (b_rec["sum_ask"] / b_rec["ask_count"]) if b_rec["ask_count"] > 0 else None
        calibration_out[b_name] = {
            "observations": n_obs,
            "distinct_markets": len(b_rec["markets"]),
            "mean_p_lower": round(mean_lo, 4) if mean_lo is not None else None,
            "mean_p_upper": round(mean_hi, 4) if mean_hi is not None else None,
            "empirical_win_rate": round(win_rate, 4) if win_rate is not None else None,
            "win_rate_minus_p_lower": round(win_rate - mean_lo, 4) if (win_rate is not None and mean_lo is not None) else None,
            "mean_best_ask_when_offered": round(mean_ask, 4) if mean_ask is not None else None,
            "offered_observations": int(b_rec["ask_count"]),
        }

    bench_exec_fills = 0
    bench_exec_pnl = ZERO
    bench_exec_fees = ZERO
    for ep_id, b_led in benchmark_broker.episodes.items():
        b_meta = benchmark_broker.episode_meta.get(ep_id) or {}
        if b_meta.get("state") == "closed" and b_led.total_bought_qty > ZERO:
            bench_exec_fills += 1
            bench_exec_pnl += b_led.realized_net_proceeds_usd - b_led.committed_cash_usd
            bench_exec_fees += b_led.total_fees_usd

    _check_sparse_adapter_runs(diag_counters)
    s2_sessions: set[str] = diag_counters.get("_schema2_sessions", set())
    if s2_sessions.intersection(diag_counters.get("_incomplete_control_clocks", ())):
        diag_counters["invalid_or_missing_raw_clocks"] += 1
    non_s2_counts: dict[str, int] = diag_counters.get("_non_schema2_counts", {})
    if any(non_s2_counts.get(s_nm, 0) > 0 for s_nm in s2_sessions):
        diag_counters["incomplete_eval_schedule_metadata"] += 1

    arms_out, had_duplicate_arm_names, emitted_ctrl_rt = _build_unique_arms_summary(runtimes)

    bench_n = int(market_favorite_60s_benchmark["eligible_markets"])
    fee_prov_verified = (
        len(settled_markets) > 0
        and markets_assumed_fee == 0
        and markets_without_fee_evidence == 0
        and fee_timeline.malformed_series_records == 0
        and diag_counters["unverified_fee_transition_clocks"] == 0
        and diag_counters["unresolved_fee_ties"] == 0
        and (any_l2_missing_batch_marker or diag_counters["contradictory_recorded_eval_fee_terms"] == 0)
        and not (s2_sessions and not any_l2_missing_batch_marker and diag_counters["malformed_eval_schedule_metadata"] > 0)
    )
    if fee_timeline.malformed_series_records > 0:
        fee_prov_label = "damaged_series_metadata"
    elif fee_prov_verified:
        fee_prov_label = "verified_series_metadata"
    elif markets_assumed_fee == 0:
        fee_prov_label = "incomplete_market_fee_coverage"
    else:
        fee_prov_label = "assumed_from_market_row"

    batch_boundaries_verified = (
        len(settled_markets) > 0
        and markets_with_ws_books == len(settled_markets)
        and markets_missing_ob_files == 0
        and any_l2_with_batch_marker
        and not any_l2_missing_batch_marker
        and markets_with_incomplete_batch == 0
    )
    if any_l2_with_batch_marker and any_l2_missing_batch_marker:
        eval_sched_mode = "mixed_partial_ws_batch_markers"
    elif any_l2_with_batch_marker and markets_with_incomplete_batch > 0:
        eval_sched_mode = "incomplete_ws_batch_boundaries"
    elif any_l2_with_batch_marker and not any_l2_missing_batch_marker:
        if markets_with_ws_books == len(settled_markets) and markets_missing_ob_files == 0:
            eval_sched_mode = "verified_ws_batch_boundaries"
        else:
            eval_sched_mode = "partial_market_ws_batch_coverage"
    else:
        eval_sched_mode = "per_frame_coalesced_no_batch_markers"

    backward_total = diag_counters["backward_raw_brti_records"] + diag_counters["backward_raw_ob_records"]
    other_unverified_reasons: list[str] = []
    if markets_with_ws_books < len(settled_markets) or markets_missing_ob_files > 0:
        other_unverified_reasons.append("missing_or_unusable_ws_orderbook_coverage")
    if markets_with_brti_coverage < len(settled_markets):
        other_unverified_reasons.append("missing_brti_observation_coverage")
    if diag_counters["brti_sql_fallback_rows"] > 0:
        other_unverified_reasons.append("brti_sqlite_fallback_missing_raw_clocks")
    if fee_timeline.malformed_series_records > 0:
        other_unverified_reasons.append("malformed_series_metadata_records_rejected")
    if diag_counters["malformed_brti_frames"] > 0 or diag_counters["malformed_ob_frames"] > 0:
        other_unverified_reasons.append("malformed_raw_frames_rejected")
    if backward_total > 0:
        other_unverified_reasons.append("backward_raw_records_detected")
    if diag_counters["cross_session_timestamp_ties"] > 0:
        other_unverified_reasons.append("cross_session_or_unclocked_timestamp_ties")
    if diag_counters["ambiguous_sibling_ties"] > 0:
        other_unverified_reasons.append("ambiguous_unclocked_sibling_tie")
    if diag_counters["cross_stream_processing_inversions"] > 0:
        other_unverified_reasons.append("cross_stream_processing_order_inversion")
    if diag_counters["missing_unforced_coalesce_clocks"] > 0:
        other_unverified_reasons.append("missing_adapter_coalesce_clock_on_unforced_delta")
    if diag_counters["invalid_or_missing_raw_clocks"] > 0:
        other_unverified_reasons.append("missing_or_invalid_raw_processing_clocks")
    if diag_counters["incomplete_eval_schedule_metadata"] > 0:
        other_unverified_reasons.append("incomplete_eval_schedule_metadata")
    if diag_counters["malformed_eval_schedule_metadata"] > 0:
        other_unverified_reasons.append("malformed_eval_schedule_metadata")
    if diag_counters["contradictory_eval_schedule_metadata"] > 0:
        other_unverified_reasons.append("contradictory_eval_schedule_metadata")
    if diag_counters["contradictory_recorded_eval_fee_terms"] > 0:
        other_unverified_reasons.append("contradictory_recorded_eval_fee_terms")
    if diag_counters["recorded_adapter_eval_exceptions"] > 0:
        other_unverified_reasons.append("recorded_adapter_eval_exceptions")
    if diag_counters["incomplete_cross_stream_proc_seq"] > 0:
        other_unverified_reasons.append("incomplete_cross_stream_proc_seq")
    if diag_counters["missing_subscription_control_evidence"] > 0:
        other_unverified_reasons.append("missing_subscription_control_evidence")
    if diag_counters["cross_session_book_brti_mismatches"] > 0:
        other_unverified_reasons.append("cross_session_book_brti_mismatch")
    if diag_counters["unresolved_fee_ties"] > 0:
        other_unverified_reasons.append("unresolved_same_utc_fee_health_tie")
    if diag_counters["unverified_fee_transition_clocks"] > 0:
        other_unverified_reasons.append("unverified_fee_transition_clocks")
    if not any(rt_i.arm == DEFAULT_WS_REPLAY_ARMS[0] for rt_i in runtimes):
        other_unverified_reasons.append("control_arm_not_included")
    if had_duplicate_arm_names:
        other_unverified_reasons.append("duplicate_replay_arm_names")
    if emitted_ctrl_rt is not None and emitted_ctrl_rt.arm != DEFAULT_WS_REPLAY_ARMS[0]:
        other_unverified_reasons.append("emitted_control_arm_mismatch")
    if (execution_latency_ms, haircut_dec, eval_min_interval_ms, prec_dec) != (250, ONE, 250, Decimal("0.0001")):
        other_unverified_reasons.append("non_default_control_execution_parameters")

    unverified_reasons = list(other_unverified_reasons)
    if not fee_prov_verified:
        unverified_reasons.append("unverified_or_assumed_fee_provenance")
    if not batch_boundaries_verified:
        unverified_reasons.append(f"unverified_batch_boundaries:{eval_sched_mode}")

    cert_flag = bool(fee_prov_verified and batch_boundaries_verified) and not other_unverified_reasons
    return {
        "generated_at_utc": utc_iso(datetime.now(timezone.utc)),
        "elapsed_seconds": round(time.monotonic() - started_mono, 3),
        "parameters": {
            "since_utc": since_utc,
            "until_utc": until_utc,
            "execution_latency_ms": execution_latency_ms,
            "depth_haircut_fraction": format(haircut_dec, "f"),
            "eval_min_interval_ms": eval_min_interval_ms,
            "balance_precision": format(prec_dec, "f"),
            "paper_only": True,
            "auto_promote_live": False,
        },
        "dataset_summary": {
            "distinct_settled_markets": len(settled_markets),
            "markets_with_ws_books": markets_with_ws_books,
            "markets_with_brti_coverage": markets_with_brti_coverage,
            "markets_missing_brti_coverage_tickers": markets_missing_brti_tickers,
            "markets_missing_ws_orderbook_files": markets_missing_ob_files,
            "markets_skipped_unconfirmed_fee_multiplier": markets_unconfirmed_fee,
            "markets_with_assumed_fee_multiplier": markets_assumed_fee,
            "fee_terms_provenance": fee_prov_label,
            "fee_provenance_verified": fee_prov_verified,
            "evaluation_scheduling_mode": eval_sched_mode,
            "control_equivalence_certified": cert_flag,
            "control_equivalence_unverified_reasons": unverified_reasons,
            "total_ws_book_messages_processed": total_ws_book_messages,
            "total_brti_receipts_loaded": diag_counters["brti_receipts_loaded"],
            "malformed_brti_frames_rejected": diag_counters["malformed_brti_frames"],
            "malformed_ws_book_frames_rejected": diag_counters["malformed_ob_frames"],
            "markets_with_complete_60s_brti": markets_with_complete_60s_brti,
            "markets_with_complete_60s_brti_causal_at_close": markets_with_complete_60s_causal,
            "settlement_expiration_compared": settlement_compared,
            "settlement_reconstruction_exact_matches": settlement_exact_matches,
            "sequence_gap_events": sequence_gap_events,
            "markets_with_sequence_gaps": markets_with_sequence_gaps,
            "final_60s_unusable_or_stale_seconds": round(final_60s_unusable_or_stale_seconds, 2),
            "final_60s_unusable_or_stale_feed_seconds": round(final_60s_unusable_or_stale_feed_seconds, 2),
            "final_60s_missing_brti_slots": final_60s_missing_brti_slots,
            "cross_session_timestamp_ties": diag_counters["cross_session_timestamp_ties"],
            "cross_stream_processing_inversions": diag_counters["cross_stream_processing_inversions"],
            "backward_raw_records_detected": (
                diag_counters["backward_raw_brti_records"] + diag_counters["backward_raw_ob_records"]
            ),
        },
        "benchmarks": {
            "hold_cash_net_pnl_usd": 0.0,
            "buy_market_favorite_at_60s": {
                "sampling_window_seconds_to_close": [55.0, 62.0],
                "execution_assumption": "instantaneous_100c_depth_walk_estimate_with_companion_broker_simulation",
                "eligible_markets": bench_n,
                "wins": int(market_favorite_60s_benchmark["wins"]),
                "win_rate": round(market_favorite_60s_benchmark["wins"] / bench_n, 4) if bench_n > 0 else None,
                "total_net_pnl_usd": _round4(market_favorite_60s_benchmark["total_net_pnl_usd"]),
                "total_fees_usd": _round4(market_favorite_60s_benchmark["total_fees_usd"]),
                "executable_simulated_fills": bench_exec_fills,
                "executable_total_net_pnl_usd": _round4(bench_exec_pnl),
                "executable_total_fees_usd": _round4(bench_exec_fees),
            },
        },
        "forecast_calibration_1s": calibration_out,
        "arms": arms_out,
    }
