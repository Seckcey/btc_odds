"""Authenticated read-only Kalshi WebSocket adapter (orderbook_delta, trade, cfbenchmarks_value).

Remains cleanly disabled unless KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH are configured.
Never transmits private keys, logs key contents, or follows cross-origin WebSocket redirects.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
from pathlib import Path
import time
import time as _sys_time
from typing import Any, Sequence
from urllib.parse import urlsplit

from ..config import ALLOWED_SERIES, ALLOWED_WS_HOSTS, LabConfig
from ..fair_value import MAX_SOURCE_RECEIPT_SKEW_MS, BrtiRingBuffer
from ..orderbook import OrderBookState
from ..storage import OperationalStore, RawEventWriter
from ..time_utils import parse_utc, utc_iso

logger = logging.getLogger(__name__)

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
except ImportError:  # pragma: no cover - optional when cryptography missing
    hashes = None
    serialization = None
    ed25519 = None
    padding = None
    rsa = None

try:
    import websockets
    import websockets.asyncio.client as _ws_async_client
except ImportError:  # pragma: no cover
    websockets = None
    _ws_async_client = None

WEBSOCKETS_AVAILABLE = websockets is not None

if _ws_async_client is not None:

    class _NoRedirectConnect(_ws_async_client.connect):
        """Refuse all HTTP 3xx WebSocket handshake redirects so auth headers never leave ALLOWED_WS_HOSTS."""

        def process_redirect(self, exc: Exception) -> Exception:
            return exc

else:  # pragma: no cover
    _NoRedirectConnect = None


def sign_ws_handshake(
    *,
    api_key_id: str,
    private_key_pem: bytes,
    ws_url: str,
    timestamp_ms: int | None = None,
) -> dict[str, str]:
    """Generate Kalshi WebSocket handshake auth headers (`timestamp + 'GET' + path`) for allowlisted WS origin."""
    if serialization is None:
        raise RuntimeError("cryptography package is required for authenticated Kalshi WebSocket signing")
    parsed_ws = urlsplit(ws_url)
    if parsed_ws.scheme != "wss" or parsed_ws.netloc not in ALLOWED_WS_HOSTS:
        raise ValueError(f"Refused to sign WebSocket handshake for non-allowlisted host: {ws_url!r}")
    ts_ms = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    ws_path = parsed_ws.path or "/trade-api/ws/v2"
    message = f"{ts_ms}GET{ws_path}".encode("utf-8")
    private_key = serialization.load_pem_private_key(private_key_pem, password=None)

    if isinstance(private_key, rsa.RSAPrivateKey):
        sig = private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
    elif isinstance(private_key, ed25519.Ed25519PrivateKey):
        sig = private_key.sign(message)
    else:
        raise ValueError(f"Unsupported private key algorithm: {type(private_key).__name__}")

    return {
        "KALSHI-ACCESS-KEY": api_key_id,
        "KALSHI-ACCESS-TIMESTAMP": str(ts_ms),
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode("ascii"),
    }


MAX_PLAUSIBLE_BRTI_PRICE = 1_000_000_000.0


def _valid_optional_pos_float_str(raw: Any) -> tuple[bool, str | None]:
    if raw is None or raw == "":
        return True, None
    if isinstance(raw, bool):
        return False, None
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return False, None
    if not math.isfinite(val) or val <= 0.0 or val > MAX_PLAUSIBLE_BRTI_PRICE:
        return False, None
    return True, str(raw)


def _valid_optional_nonneg_int(raw: Any) -> tuple[bool, int | None]:
    if raw is None or raw == "":
        return True, None
    if isinstance(raw, bool):
        return False, None
    if isinstance(raw, int):
        return (True, raw) if raw >= 0 else (False, None)
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer() or raw < 0.0:
            return False, None
        return True, int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return True, None
        if not s.isdigit():
            return False, None
        return True, int(s)
    return False, None


def parse_cfbenchmarks_value_message(
    envelope: dict[str, Any],
    *,
    received_at_utc: str,
    raw_json_text: str | None = None,
    max_skew_ms: int = MAX_SOURCE_RECEIPT_SKEW_MS,
) -> dict[str, Any]:
    """Parse and strictly validate a Kalshi `cfbenchmarks_value` BRTI frame before persistence or ring ingestion."""
    channel = str(envelope.get("type", "cfbenchmarks_value"))
    msg = envelope.get("msg") or {}
    index_id = str(msg.get("index_id") or "")
    raw_data_str = msg.get("data")
    try:
        inner_data = json.loads(raw_data_str) if isinstance(raw_data_str, str) else (raw_data_str or {})
    except (TypeError, ValueError):
        inner_data = {}
    if not isinstance(inner_data, dict):
        inner_data = {}

    recv_dt = parse_utc(received_at_utc)
    raw_time = inner_data.get("time")
    source_ts_ms: int | None = None
    source_ts_valid = False
    if (
        raw_time is not None
        and recv_dt is not None
        and not isinstance(raw_time, bool)
        and not (isinstance(raw_time, float) and not raw_time.is_integer())
    ):
        try:
            parsed_ms = int(raw_time)
            recv_ms = int(round(recv_dt.timestamp() * 1000.0))
            if parsed_ms > 0 and abs(parsed_ms - recv_ms) <= max_skew_ms:
                source_ts_ms = parsed_ms
                source_ts_valid = True
        except (TypeError, ValueError):
            source_ts_valid = False

    ok_val, value_str = _valid_optional_pos_float_str(inner_data.get("value"))
    avg_60s = msg.get("avg_60s_data") if isinstance(msg.get("avg_60s_data"), dict) else {}
    final_15m = (
        msg.get("last_60s_windowed_average_15min")
        if isinstance(msg.get("last_60s_windowed_average_15min"), dict)
        else {}
    )
    ok_a60, a60_str = _valid_optional_pos_float_str(avg_60s.get("value"))
    ok_w60, w60_int = _valid_optional_nonneg_int(avg_60s.get("window_size"))
    ok_f15, f15_str = _valid_optional_pos_float_str(final_15m.get("value"))
    ok_w15, w15_int = _valid_optional_nonneg_int(final_15m.get("window_size"))

    frame_valid = (
        channel == "cfbenchmarks_value"
        and index_id == "BRTI"
        and source_ts_valid
        and ok_val
        and value_str is not None
        and ok_a60
        and ok_w60
        and ok_f15
        and ok_w15
    )
    return {
        "index_id": index_id,
        "source_ts_ms": source_ts_ms if frame_valid else None,
        "source_ts_valid": frame_valid,
        "received_at_utc": received_at_utc,
        "value": value_str or "0",
        "avg_60s_value": a60_str,
        "avg_60s_window_size": w60_int,
        "final_15m_avg_value": f15_str,
        "final_15m_window_size": w15_int,
        "channel": channel,
        "raw_json": raw_json_text or json.dumps(envelope, separators=(",", ":")),
        "raw": envelope,
    }


def validated_brti_observation(row: dict[str, Any]) -> dict[str, Any] | None:
    """Validate a stored tick against its original envelope before startup or replay."""
    if row.get("index_id") != "BRTI" or row.get("channel") != "cfbenchmarks_value":
        return None
    raw = row.get("raw_json")
    if not isinstance(raw, str):
        return None
    try:
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or not isinstance(envelope.get("msg"), dict):
            return None
        parsed = parse_cfbenchmarks_value_message(
            envelope, received_at_utc=str(row["received_at_utc"]), raw_json_text=raw
        )
        if not parsed["source_ts_valid"] or parsed["source_ts_ms"] != row["source_ts_ms"]:
            return None
        for field in ("value", "avg_60s_value"):
            actual, stored = parsed.get(field), row.get(field)
            if actual is None and stored is None:
                continue
            if float(actual) != float(stored):
                return None
        return parsed
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None


class KalshiWebSocketAdapter:
    """Configurable read-only WebSocket streaming adapter for orderbook_delta, trade, and BRTI."""

    GAP_RECOVERY_DEBOUNCE_SECONDS = 2.0
    LIVE_EVAL_MIN_INTERVAL_SECONDS = 0.25
    ERROR_EVENT_THROTTLE_SECONDS = 60.0
    # The price readers reject anything older than 1.5 seconds. Two
    # consecutive stale batches mean we need a fresh snapshot.
    STALE_L2_FAST_FORWARD_SECONDS = 1.5
    # One update this late with nothing newer queued has already used most of
    # the five seconds a round allows. Do not wait for a second one.
    SEVERE_L2_LAG_SECONDS = 3.0
    # Both clocks run from when the last fresh book was sent. First ask for a
    # snapshot on the open socket, which also covers a quiet market. Then replace
    # the socket early enough for a new book to arrive within five seconds.
    L2_SNAPSHOT_SECONDS = 2.5
    L2_SNAPSHOT_GAP_SECONDS = 1.0
    L2_SILENCE_SECONDS = 3.5
    L2_HEALTHY_SECONDS = 5.0
    L2_WAKE_SECONDS = 0.25
    L2_CLOSE_SECONDS = 0.25
    ROTATION_DRAIN_SECONDS = 1.0
    FAST_FORWARD_RECONNECT_BACKOFF_SECONDS = 0.15
    # After a healthy spell the first retry is quick. Repeated failures still back off.
    HEALTHY_RECONNECT_BACKOFF_SECONDS = 0.25

    def __init__(
        self,
        config: LabConfig,
        store: OperationalStore,
        raw_writer: RawEventWriter,
        session_id: str,
        coordinator: Any | None = None,
        get_active_market_meta: Any | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.raw_writer = raw_writer
        self.session_id = session_id
        self.coordinator = coordinator
        self.get_active_market_meta = get_active_market_meta
        self.books: dict[str, OrderBookState] = {}
        self.active_tickers: set[str] = set()
        # Subscribed rounds that are out of use. Their frames are recorded as inactive and never applied.
        self._paused_tickers: set[str] = set()
        self._sid_tickers: dict[str, set[str]] = {"orderbook_delta": set(), "trade": set()}
        self._pending_initial_tickers: set[str] = set()
        self.orderbook_sid: int | None = None
        self.trade_sid: int | None = None
        self.brti_sid: int | None = None
        self.latest_brti: dict[str, Any] | None = None
        self.brti_ring = BrtiRingBuffer(max_seconds=2400)
        self._hydrate_brti_ring()
        self._last_seq_by_sid: dict[tuple[str, int], int] = {}
        self._last_gap_recovery_mono: dict[str, float] = {}
        self._last_eval_mono: dict[str, float] = {}
        self._last_top_quote: dict[str, tuple[Any, ...]] = {}
        self._last_throttled_event_mono: dict[str, float] = {}
        self._cmd_id = 0
        self._state = "disabled_missing_credentials" if not config.credentials_configured else "ready"
        self._l2_connected = False
        self._brti_connected = False
        self._last_error: str | None = None
        self._messages_received = 0
        self._last_message_utc: str | None = None
        self._deferred_ws_trades: list[dict[str, Any]] | None = None
        self._deferred_eval_requests: dict[str, tuple[str, bool, bool]] | None = None
        self._current_batch_eval_boundary: bool | None = None
        self._adapter_proc_seq: int = 0
        self._l2_clear_gen: int = 0
        self._refresh_counts = {"silence": 0, "stale": 0}
        self._snapshot_requests = 0
        self._round_close: tuple[str, Any] | None = None
        self._l2_batch_seq: int = 0
        self._current_l2_batch_id: int | None = None
        self._staged_raw_ws_writes: list[dict[str, Any]] | None = None
        self._eval_ran_completed_ns: dict[str, int] = {}
        self._eval_schedule_trace: dict[str, dict[str, Any]] = {}
        self._batch_latest_l2_exchange_ms: int | None = None
        self._batch_latest_l2_recv_utc: str | None = None

    def _emit_raw_ws_record(
        self,
        *,
        stream: str,
        raw_text: str,
        data: dict[str, Any],
        ticker: str | None,
        ts: str,
        boundary: bool | None,
        proc_seq: int | None,
        ad_mono_ns: int | None,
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
        writer_mono_ns: int | None = None,
    ) -> None:
        if hasattr(self.raw_writer, "append_raw_ws_json"):
            if (
                boundary is not None
                or proc_seq is not None
                or eval_completed_mono_ns is not None
                or eval_gate_mono_ns is not None
                or eval_outcome is not None
                or eval_schema_version is not None
                or ticker_active is not None
                or sid_seq_rejected is not None
                or batch_post_degraded is not None
                or l2_clear_gen is not None
                or l2_batch_id is not None
                or brti_eval_decisions is not None
                or writer_mono_ns is not None
            ):
                self.raw_writer.append_raw_ws_json(
                    stream=stream,
                    raw_json_text=raw_text,
                    parsed_fallback=data,
                    ticker=ticker,
                    received_at_utc=ts,
                    batch_eval_boundary=boundary,
                    adapter_proc_seq=proc_seq,
                    adapter_mono_ns=ad_mono_ns,
                    eval_completed_mono_ns=eval_completed_mono_ns,
                    eval_gate_mono_ns=eval_gate_mono_ns,
                    eval_outcome=eval_outcome,
                    eval_schema_version=eval_schema_version,
                    eval_fee_confirmed=eval_fee_confirmed,
                    eval_fee_multiplier=eval_fee_multiplier,
                    ticker_active=ticker_active,
                    sid_seq_rejected=sid_seq_rejected,
                    batch_post_degraded=batch_post_degraded,
                    l2_clear_gen=l2_clear_gen,
                    l2_batch_id=l2_batch_id,
                    brti_eval_decisions=brti_eval_decisions,
                    monotonic_ns_override=writer_mono_ns,
                )
            else:
                self.raw_writer.append_raw_ws_json(
                    stream=stream,
                    raw_json_text=raw_text,
                    parsed_fallback=data,
                    ticker=ticker,
                    received_at_utc=ts,
                )
        else:
            payload: dict[str, Any] = {"ws_message": data}
            if boundary is not None:
                payload["batch_eval_boundary"] = boundary
            if proc_seq is not None:
                payload["adapter_proc_seq"] = proc_seq
            if ad_mono_ns is not None:
                payload["adapter_mono_ns"] = ad_mono_ns
            if eval_gate_mono_ns is not None:
                payload["eval_gate_mono_ns"] = eval_gate_mono_ns
            if eval_completed_mono_ns is not None:
                payload["eval_completed_mono_ns"] = eval_completed_mono_ns
            if eval_outcome is not None:
                payload["eval_outcome"] = eval_outcome
            if eval_schema_version is not None:
                payload["eval_schema_version"] = eval_schema_version
            if eval_fee_confirmed is not None:
                payload["eval_fee_confirmed"] = eval_fee_confirmed
            if eval_fee_multiplier is not None:
                payload["eval_fee_multiplier"] = eval_fee_multiplier
            if ticker_active is not None:
                payload["ticker_active"] = ticker_active
            if sid_seq_rejected is not None:
                payload["sid_seq_rejected"] = sid_seq_rejected
            if batch_post_degraded is not None:
                payload["batch_post_degraded"] = batch_post_degraded
            if l2_clear_gen is not None:
                payload["l2_clear_gen"] = l2_clear_gen
            if l2_batch_id is not None:
                payload["l2_batch_id"] = l2_batch_id
            if brti_eval_decisions is not None:
                payload["brti_eval_decisions"] = brti_eval_decisions
            self.raw_writer.append(
                stream=stream,
                ticker=ticker,
                payload=payload,
                received_at_utc=ts,
            )

    def _flush_staged_raw_ws_writes(self, *, batch_interrupted: bool = False) -> None:
        staged = self._staged_raw_ws_writes
        if not staged:
            return
        items = list(staged)
        staged.clear()
        has_coord = self.coordinator is not None
        # A rejected trailing receipt never replaced the last scheduled decision.
        brti_boundary = next((it for it in reversed(items) if it.get("brti_accepted")), None)
        interrupted_last = {}
        if batch_interrupted and has_coord:
            interrupted_last = {it["ticker"]: it for it in items if it["stream"] == "orderbook_ws"}
        for item in items:
            stream = item["stream"]
            tkr = item["ticker"]
            boundary = False if (batch_interrupted and stream == "orderbook_ws") else item["boundary"]
            eval_done_ns: int | None = None
            eval_gate_ns: int | None = None
            eval_outcome: str | None = None
            eval_schema_ver: int | None = 2 if (has_coord and stream in ("orderbook_ws", "brti_ws")) else None
            eval_fee_conf: bool | None = None
            eval_fee_mult: str | None = None
            tkr_active: bool | None = item.get("ticker_active")
            sid_rej: bool | None = True if item.get("sid_seq_rejected") else None
            post_deg: bool | None = None
            clear_gen: int | None = item.get("l2_clear_gen")
            batch_id: int | None = item.get("l2_batch_id")
            brti_decs: dict[str, Any] | None = None
            if stream == "orderbook_ws" and has_coord and item.get("degraded_after_local_apply") is False:
                post_deg = False
            if stream == "orderbook_ws" and interrupted_last.get(tkr) is item:
                eval_outcome = "batch_interrupted"
            elif stream == "orderbook_ws" and boundary is True and tkr:
                tr = self._eval_schedule_trace.get(tkr)
                eval_done_ns = self._eval_ran_completed_ns.get(tkr)
                bk_cur = self.books.get(tkr)
                deg_after_local = item.get("degraded_after_local_apply", item["degraded_at_stage"])
                if not sid_rej and not deg_after_local and bk_cur is not None and bk_cur.degraded_gap_detected:
                    post_deg = True
                if tr is not None:
                    eval_gate_ns = tr.get("gate_ns")
                    eval_outcome = tr.get("outcome")
                    eval_fee_conf = tr.get("fee_confirmed")
                    eval_fee_mult = tr.get("fee_multiplier")
                elif has_coord:
                    if sid_rej:
                        eval_outcome = "sid_seq_rejected"
                    elif post_deg:
                        eval_outcome = "degraded_post_batch_skip"
                    elif tkr_active is False:
                        eval_outcome = "inactive_ticker"
                    else:
                        eval_outcome = "not_scheduled"
            elif stream == "brti_ws":
                boundary = not batch_interrupted and item is brti_boundary
                if has_coord:
                    brti_decs = {tk: dict(tv) for tk, tv in self._eval_schedule_trace.items()} if boundary else {}
                    eval_done_ns = max((tv["completed_ns"] for tv in brti_decs.values() if "completed_ns" in tv), default=None)
            self._emit_raw_ws_record(
                stream=stream,
                raw_text=item["raw_text"],
                data=item["data"],
                ticker=tkr,
                ts=item["ts"],
                boundary=boundary,
                proc_seq=item["proc_seq"],
                ad_mono_ns=item["ad_mono_ns"],
                eval_completed_mono_ns=eval_done_ns,
                eval_gate_mono_ns=eval_gate_ns,
                eval_outcome=eval_outcome,
                eval_schema_version=eval_schema_ver,
                eval_fee_confirmed=eval_fee_conf,
                eval_fee_multiplier=eval_fee_mult,
                ticker_active=tkr_active,
                sid_seq_rejected=sid_rej,
                batch_post_degraded=post_deg,
                l2_clear_gen=clear_gen,
                l2_batch_id=batch_id,
                brti_eval_decisions=brti_decs,
                writer_mono_ns=item["writer_mono_ns"],
            )

    def _append_ws_raw(
        self,
        *,
        stream: str,
        raw_text: str,
        data: dict[str, Any],
        ticker: str | None,
        ts: str,
        ticker_active: bool | None = None,
        sid_seq_rejected: bool | None = None,
    ) -> dict[str, Any] | None:
        boundary: bool | None = None
        proc_seq: int | None = None
        ad_mono_ns: int | None = None
        clear_gen: int | None = None
        batch_id: int | None = None
        if stream in ("orderbook_ws", "brti_ws", "ws_subscription"):
            self._adapter_proc_seq += 1
            proc_seq = self._adapter_proc_seq
            ad_mono_ns = int(round(time.monotonic() * 1_000_000_000))
        if stream in ("orderbook_ws", "brti_ws"):
            clear_gen = self._l2_clear_gen
        if stream == "orderbook_ws":
            boundary = True if self._deferred_eval_requests is None else bool(self._current_batch_eval_boundary)
            if self._current_l2_batch_id is not None:
                batch_id = self._current_l2_batch_id
            else:
                self._l2_batch_seq += 1
                batch_id = self._l2_batch_seq
        if self._staged_raw_ws_writes is not None:
            bk_stage = self.books.get(ticker) if ticker else None
            mono_ns_fn = getattr(time, "monotonic_ns", None)
            staged_entry: dict[str, Any] = {
                "stream": stream,
                "raw_text": raw_text,
                "data": data,
                "ticker": ticker,
                "ts": ts,
                "boundary": boundary,
                "proc_seq": proc_seq,
                "ad_mono_ns": ad_mono_ns,
                "writer_mono_ns": mono_ns_fn() if callable(mono_ns_fn) else _sys_time.monotonic_ns(),
                "degraded_at_stage": bool(bk_stage.degraded_gap_detected) if bk_stage is not None else False,
                "ticker_active": ticker_active,
                "sid_seq_rejected": sid_seq_rejected,
                "l2_clear_gen": clear_gen,
                "l2_batch_id": batch_id,
            }
            self._staged_raw_ws_writes.append(staged_entry)
            return staged_entry
        self._emit_raw_ws_record(
            stream=stream,
            raw_text=raw_text,
            data=data,
            ticker=ticker,
            ts=ts,
            boundary=boundary,
            proc_seq=proc_seq,
            ad_mono_ns=ad_mono_ns,
            ticker_active=ticker_active,
            sid_seq_rejected=sid_seq_rejected,
            l2_clear_gen=clear_gen,
            l2_batch_id=batch_id,
        )
        return None

    def _record_l2_books_cleared(self, *, reason: str, ts: str | None = None) -> None:
        had_books = bool(self.books)
        prev_sid = self.orderbook_sid
        self.books.clear()
        if not had_books:
            return
        self._l2_clear_gen += 1
        eff_ts = ts or utc_iso()
        ctrl_obj: dict[str, Any] = {
            "type": "_adapter_l2_books_cleared",
            "reason": reason,
            "l2_clear_gen": self._l2_clear_gen,
        }
        if prev_sid is not None:
            ctrl_obj["sid"] = int(prev_sid)
        ctrl_text = json.dumps(ctrl_obj, separators=(",", ":"))
        self._append_ws_raw(stream="ws_subscription", raw_text=ctrl_text, data=ctrl_obj, ticker=None, ts=eff_ts)

    def _is_active(self, ticker: str) -> bool:
        return ticker not in self._paused_tickers and (not self.active_tickers or ticker in self.active_tickers)

    def pause(self, ticker: str) -> None:
        """Stop using a round's prices at once. Sends nothing, and drops its book so it cannot come back later."""
        if ticker in self._paused_tickers:
            return
        self._paused_tickers.add(ticker)
        if ticker in self.books:
            self._record_l2_books_cleared(reason="round_paused")

    def _build_resume_commands(self, ticker: str) -> list[dict[str, Any]] | None:
        """Subscribe a paused round again for a new snapshot. It stays paused until that can be sent."""
        if self.orderbook_sid is None:
            return None
        self._paused_tickers.discard(ticker)
        # An update that arrives before the snapshot must not send the same request again.
        self._last_gap_recovery_mono[ticker] = time.monotonic()
        return self._resubscribe_commands(self.orderbook_sid, [ticker])

    def _resubscribe_commands(self, sid: int, tickers: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "id": self._next_id(),
                "cmd": "update_subscription",
                "params": {"sid": sid, "action": action, "market_tickers": tickers},
            }
            for action in ("delete_markets", "add_markets")
        ]

    def _flush_deferred_ws_trades(self) -> None:
        if self._deferred_ws_trades:
            pending = list(self._deferred_ws_trades)
            self._deferred_ws_trades.clear()
            self.store.insert_public_trades(pending, source_mode="ws_trade")

    def _hydrate_brti_ring(self) -> None:
        """Hydrate only observations consistent with the recorded BRTI envelope."""
        if not hasattr(self.store, "get_recent_brti_observations"):
            return
        for row in self.store.get_recent_brti_observations(limit=2400):
            parsed = validated_brti_observation(row)
            if parsed is not None:
                self.brti_ring.append(
                    source_ts_ms=parsed["source_ts_ms"],
                    received_at_utc=str(row["received_at_utc"]),
                    value=parsed["value"],
                    avg_60s_value=parsed.get("avg_60s_value"),
                    avg_60s_window_size=parsed.get("avg_60s_window_size"),
                    final_15m_avg_value=parsed.get("final_15m_avg_value"),
                    final_15m_window_size=parsed.get("final_15m_window_size"),
                )

    def _record_throttled_health_event(
        self,
        *,
        key: str,
        severity: str,
        event_type: str,
        message: str,
        ticker: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        now_m = time.monotonic()
        if (now_m - self._last_throttled_event_mono.get(key, -999.0)) < self.ERROR_EVENT_THROTTLE_SECONDS:
            return
        self._last_throttled_event_mono[key] = now_m
        self.store.record_health_event(
            session_id=self.session_id,
            severity=severity,
            event_type=event_type,
            source="kalshi_ws",
            ticker=ticker,
            message=message,
            details=details,
        )

    @property
    def is_connected(self) -> bool:
        return self._state == "connected"

    def is_live_book_fresh(self, ticker: str, now_utc: str | None = None, max_age_seconds: float = 2.5) -> bool:
        """Return True only when the WebSocket is actively connected and holds a fresh usable book for ticker."""
        if self._state != "connected":
            return False
        book = self.books.get(ticker)
        if book is None or not book.is_usable or book.crossed_book:
            return False
        now_dt = parse_utc(now_utc or utc_iso())
        book_dt = parse_utc(book.local_received_at_utc)
        if now_dt is None or book_dt is None:
            return False
        return (now_dt - book_dt).total_seconds() <= max_age_seconds

    def status_dict(self) -> dict[str, Any]:
        if not self.config.credentials_configured:
            return {
                "enabled": False,
                "state": "disabled_missing_credentials",
                "ws_url": self.config.kalshi_ws_url,
                "channels_planned": ["orderbook_delta", "trade", "cfbenchmarks_value:BRTI"],
                "messages_received": 0,
                "last_message_utc": None,
                "note": (
                    "Read-only API key credentials not configured. Running public REST collection; "
                    "real-time L2 deltas, streaming trades, and Kalshi BRTI stream require KALSHI_API_KEY_ID "
                    "and KALSHI_PRIVATE_KEY_PATH."
                ),
            }
        return {
            "enabled": True,
            "state": self._state,
            "ws_url": self.config.kalshi_ws_url,
            "active_tickers": sorted(self.active_tickers),
            "orderbook_refreshes": dict(self._refresh_counts),
            "orderbook_snapshot_requests": self._snapshot_requests,
            "orderbook_sid": self.orderbook_sid,
            "trade_sid": self.trade_sid,
            "brti_sid": self.brti_sid,
            "messages_received": self._messages_received,
            "last_message_utc": self._last_message_utc,
            "last_error": self._last_error,
        }

    def _next_id(self) -> int:
        self._cmd_id += 1
        return self._cmd_id

    def build_rotation_commands(self, new_ticker: str) -> list[dict[str, Any]]:
        """Unsubscribe expired market tickers and subscribe new_ticker across orderbook_delta and trade sids."""
        if not self._pending_initial_tickers and self.active_tickers:
            self._pending_initial_tickers = set(self.active_tickers)
        expired = sorted(t for t in self.active_tickers if t != new_ticker)
        if new_ticker not in self.active_tickers:
            # A new round starts from its own snapshot, never from a book left over from before.
            self.books.pop(new_ticker, None)
        commands: list[dict[str, Any]] = []
        for ch_name, sid in (("orderbook_delta", self.orderbook_sid), ("trade", self.trade_sid)):
            if sid is None:
                continue
            ch_current = self._sid_tickers.get(ch_name) or set(self.active_tickers)
            ch_expired = sorted(t for t in ch_current if t != new_ticker)
            if ch_expired:
                commands.append(
                    {
                        "id": self._next_id(),
                        "cmd": "update_subscription",
                        "params": {
                            "sid": sid,
                            "action": "delete_markets",
                            "market_tickers": ch_expired,
                        },
                    }
                )
            if new_ticker not in ch_current:
                commands.append(
                    {
                        "id": self._next_id(),
                        "cmd": "update_subscription",
                        "params": {
                            "sid": sid,
                            "action": "add_markets",
                            "market_tickers": [new_ticker],
                        },
                    }
                )
            self._sid_tickers[ch_name] = {new_ticker}
        for old_t in expired:
            self.books.pop(old_t, None)
            self._last_gap_recovery_mono.pop(old_t, None)
            self._last_eval_mono.pop(old_t, None)
            self._last_top_quote.pop(old_t, None)
        self.active_tickers = {new_ticker}
        self._paused_tickers.clear()
        self.store.record_health_event(
            session_id=self.session_id,
            severity="info",
            event_type="ws_market_rotation",
            source="kalshi_ws",
            ticker=new_ticker,
            message=f"Rotated WebSocket subscriptions to {new_ticker}" + (f" (removed {', '.join(expired)})" if expired else ""),
            details={
                "new_ticker": new_ticker,
                "removed_tickers": expired,
                "orderbook_sid": self.orderbook_sid,
                "trade_sid": self.trade_sid,
            },
        )
        return commands

    def _build_debounced_resubscribe_commands(self, tickers: list[str], reason: str, seq: int | None, raw_sid: Any) -> list[dict[str, Any]] | None:
        if not tickers:
            return None
        now_m = time.monotonic()
        due_tickers: list[str] = []
        for tkr in tickers:
            bk = self.books.setdefault(tkr, OrderBookState(ticker=tkr))
            bk.degraded_gap_detected = True
            bk.gap_reason = reason
            last_rec = self._last_gap_recovery_mono.get(tkr, -999.0)
            if (now_m - last_rec) >= self.GAP_RECOVERY_DEBOUNCE_SECONDS:
                self._last_gap_recovery_mono[tkr] = now_m
                due_tickers.append(tkr)
        if not due_tickers:
            return None
        self.store.record_health_event(
            session_id=self.session_id,
            severity="warning",
            event_type="ws_orderbook_sequence_gap",
            source="kalshi_ws",
            ticker=due_tickers[0],
            message=reason,
            details={"seq": seq, "sid": raw_sid, "affected_tickers": due_tickers},
        )
        target_sid = self.orderbook_sid if self.orderbook_sid is not None else (int(raw_sid) if raw_sid is not None else None)
        if target_sid is None:
            return None
        return self._resubscribe_commands(target_sid, due_tickers)

    def _maybe_evaluate_live(
        self,
        ticker: str,
        decision_utc: str,
        *,
        force: bool = False,
        is_book_event: bool = True,
    ) -> None:
        if self.coordinator is None or self.get_active_market_meta is None:
            return
        gate_ns: int | None = None
        try:
            mkt = self.get_active_market_meta()
            if not isinstance(mkt, dict) or mkt.get("ticker") != ticker:
                self._eval_schedule_trace[ticker] = {"gate_ns": None, "outcome": "inactive_market"}
                return
            book = self.books.get(ticker)
            if book is None or not book.is_usable or book.crossed_book:
                self._eval_schedule_trace[ticker] = {"gate_ns": None, "outcome": "degraded_or_unusable_skip"}
                return
            yb0 = book.best_bid_level("yes") if hasattr(book, "best_bid_level") else (book.bids_descending("yes") or [None])[0]
            nb0 = book.best_bid_level("no") if hasattr(book, "best_bid_level") else (book.bids_descending("no") or [None])[0]
            top_sig = (
                yb0[0] if yb0 else None,
                yb0[1] if yb0 else None,
                nb0[0] if nb0 else None,
                nb0[1] if nb0 else None,
            )
            now_m = time.monotonic()
            gate_ns = int(round(now_m * 1_000_000_000))
            within_coalesce_window = (now_m - self._last_eval_mono.get(ticker, 0.0)) < self.LIVE_EVAL_MIN_INTERVAL_SECONDS
            if not force and within_coalesce_window:
                self._eval_schedule_trace[ticker] = {"gate_ns": gate_ns, "outcome": "coalesced_skip"}
                return
            elif not force and top_sig == self._last_top_quote.get(ticker) and not self.coordinator.broker.has_active_orders:
                self._eval_schedule_trace[ticker] = {"gate_ns": gate_ns, "outcome": "unchanged_top_quote_skip"}
                return

            self._flush_deferred_ws_trades()
            self._last_top_quote[ticker] = top_sig
            self._last_eval_mono[ticker] = now_m
            fee_conf_now = bool(self.coordinator.broker.fee_terms_confirmed)
            fee_mult_now = str(self.coordinator.broker.fee_multiplier)
            self.coordinator.evaluate_live_tick(
                market_meta=mkt,
                book=book.immutable_copy(),
                decision_utc=decision_utc,
                settlement_context=self.latest_brti,
                brti_ring=self.brti_ring,
                is_book_event=is_book_event,
            )
            done_m = time.monotonic()
            done_ns = int(round(done_m * 1_000_000_000))
            self._last_eval_mono[ticker] = done_m
            self._eval_ran_completed_ns[ticker] = done_ns
            self._eval_schedule_trace[ticker] = {
                "gate_ns": gate_ns,
                "completed_ns": done_ns,
                "outcome": "evaluated",
                "fee_confirmed": fee_conf_now,
                "fee_multiplier": fee_mult_now,
            }
        except Exception as exc:
            self._eval_schedule_trace[ticker] = {"gate_ns": gate_ns, "outcome": "eval_exception"}
            logger.exception("Isolated coordinator evaluation exception inside WS adapter: %s", exc)
            self._record_throttled_health_event(
                key="ws_coordinator_eval_error",
                severity="error",
                event_type="ws_coordinator_eval_error",
                ticker=ticker,
                message=f"Coordinator evaluation exception isolated from WebSocket stream: {type(exc).__name__}: {exc}",
            )
        finally:
            # BRTI carries per-ticker clocks, including early returns and exceptions.
            trace = self._eval_schedule_trace.get(ticker)
            if not is_book_event and trace is not None and "completed_ns" not in trace:
                done = int(round(time.monotonic() * 1_000_000_000))
                trace["gate_ns"] = gate_ns if gate_ns is not None else done
                trace["completed_ns"] = done

    def _schedule_or_evaluate_live(
        self,
        ticker: str,
        decision_utc: str,
        *,
        force: bool = False,
        is_book_event: bool = True,
    ) -> None:
        # Already-resting paper orders see every valid book, independent of
        # whether scoring is deferred, coalesced, unavailable or fails.
        if is_book_event and self.coordinator is not None and self.coordinator.broker.has_active_orders:
            bk = self.books.get(ticker)
            if bk is not None and bk.is_usable and not bk.crossed_book:
                if self.coordinator.process_book_arrival_only(bk.immutable_copy(), decision_utc):
                    force = True
        if self._deferred_eval_requests is not None:
            prev = self._deferred_eval_requests.get(ticker)
            self._deferred_eval_requests[ticker] = (
                decision_utc,
                bool(force or (prev and prev[1])),
                bool(is_book_event or (prev and prev[2])),
            )
            return
        self._maybe_evaluate_live(ticker, decision_utc, force=force, is_book_event=is_book_event)

    def handle_ws_message(
        self,
        raw_text: str,
        *,
        received_at_utc: str | None = None,
        conn_tag: str = "default",
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Process one incoming WS JSON message; return optional recovery command(s) to send."""
        owns_stage = self._staged_raw_ws_writes is None
        single_interrupted = False
        if owns_stage:
            self._staged_raw_ws_writes = []
            self._eval_ran_completed_ns = {}
            self._eval_schedule_trace = {}
        try:
            return self._handle_ws_message_inner(raw_text, received_at_utc=received_at_utc, conn_tag=conn_tag)
        except BaseException:
            single_interrupted = True
            raise
        finally:
            if owns_stage:
                try:
                    self._flush_staged_raw_ws_writes(batch_interrupted=single_interrupted)
                finally:
                    self._staged_raw_ws_writes = None
                    self._eval_ran_completed_ns = {}
                    self._eval_schedule_trace = {}

    def _handle_ws_message_inner(
        self,
        raw_text: str,
        *,
        received_at_utc: str | None = None,
        conn_tag: str = "default",
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        ts = received_at_utc or utc_iso()
        data = json.loads(raw_text)
        msg_type = data.get("type")
        self._messages_received += 1
        self._last_message_utc = ts

        if msg_type == "subscribed":
            msg = data.get("msg") or {}
            channel = msg.get("channel")
            sid_val = data.get("sid") if data.get("sid") is not None else msg.get("sid")
            if sid_val is not None:
                self._last_seq_by_sid.pop((conn_tag, int(sid_val)), None)
            if channel == "orderbook_delta":
                self.orderbook_sid = sid_val
                if sid_val is not None and conn_tag != "brti":
                    self._append_ws_raw(stream="ws_subscription", raw_text=raw_text, data=data, ticker=None, ts=ts)
            elif channel == "trade":
                self.trade_sid = sid_val
            elif channel == "cfbenchmarks_value":
                self.brti_sid = sid_val
            if channel in ("orderbook_delta", "trade") and sid_val is not None:
                if not self._pending_initial_tickers and self.active_tickers:
                    self._pending_initial_tickers = set(self.active_tickers)
                subscribed_on_server = set(self._sid_tickers.get(channel) or self._pending_initial_tickers or self.active_tickers)
                self._sid_tickers[channel] = set(subscribed_on_server)
                if self.active_tickers and subscribed_on_server != self.active_tickers:
                    catchup_cmds: list[dict[str, Any]] = []
                    to_del = sorted(subscribed_on_server - self.active_tickers)
                    to_add = sorted(self.active_tickers - subscribed_on_server)
                    if to_del:
                        catchup_cmds.append(
                            {
                                "id": self._next_id(),
                                "cmd": "update_subscription",
                                "params": {"sid": sid_val, "action": "delete_markets", "market_tickers": to_del},
                            }
                        )
                    if to_add:
                        catchup_cmds.append(
                            {
                                "id": self._next_id(),
                                "cmd": "update_subscription",
                                "params": {"sid": sid_val, "action": "add_markets", "market_tickers": to_add},
                            }
                        )
                    self._sid_tickers[channel] = set(self.active_tickers)
                    return catchup_cmds or None
            return None

        # Advance shared per-subscription sequence cursor for EVERY sequenced envelope on a sid (including ok/ack/snapshot frames)
        raw_sid = data.get("sid")
        raw_seq = data.get("seq")
        sid_seq_ok: bool | None = None
        if raw_sid is not None and raw_seq is not None:
            sid_int = int(raw_sid)
            sid_key = (conn_tag, sid_int)
            seq_int = int(raw_seq)
            prev_seq = self._last_seq_by_sid.get(sid_key)
            if prev_seq is None:
                if msg_type != "orderbook_delta":
                    self._last_seq_by_sid[sid_key] = seq_int
                    sid_seq_ok = True
                else:
                    sid_seq_ok = False
            elif seq_int == prev_seq and msg_type != "orderbook_delta":
                sid_seq_ok = True
            elif seq_int == prev_seq + 1:
                self._last_seq_by_sid[sid_key] = seq_int
                sid_seq_ok = True
            else:
                self._last_seq_by_sid[sid_key] = seq_int
                sid_seq_ok = False

            # If a gap occurred on the orderbook subscription, latch any populated active books degraded BEFORE ticker filtering!
            # A snapshot repairs ONLY the ticker it carries, never hiding a gap on other active tickers sharing the sid.
            is_ob_sid = conn_tag != "brti" and (
                (self.orderbook_sid is not None and sid_int == int(self.orderbook_sid))
                or (msg_type in ("orderbook_snapshot", "orderbook_delta"))
            )
            if msg_type not in ("orderbook_snapshot", "orderbook_delta", "trade", "cfbenchmarks_value") and conn_tag != "brti":
                self._append_ws_raw(stream="ws_subscription", raw_text=raw_text, data=data, ticker=None, ts=ts)
            if sid_seq_ok is False and is_ob_sid:
                msg_obj = data.get("msg") or {}
                t_cand = str(msg_obj.get("market_ticker") or "")
                if msg_type != "orderbook_snapshot":
                    if t_cand.startswith(ALLOWED_SERIES + "-"):
                        is_act_rej = self._is_active(t_cand)
                        self._append_ws_raw(
                            stream="orderbook_ws",
                            raw_text=raw_text,
                            data=data,
                            ticker=t_cand,
                            ts=ts,
                            ticker_active=is_act_rej,
                            sid_seq_rejected=True,
                        )
                    if self.active_tickers:
                        affected = [t for t in sorted(self.active_tickers) if t in self.books]
                    else:
                        affected = [t_cand] if t_cand.startswith(ALLOWED_SERIES + "-") else []
                    return self._build_debounced_resubscribe_commands(
                        affected,
                        reason=f"sid_sequence_gap_at_seq_{seq_int}",
                        seq=seq_int,
                        raw_sid=raw_sid,
                    )
                # msg_type == "orderbook_snapshot" with a preceding sid sequence gap:
                # Degrade & recover all OTHER populated active books while allowing this snapshot to apply below if active!
                other_affected = [t for t in sorted(self.active_tickers) if t in self.books and t != t_cand]
                if other_affected:
                    rec_cmds = self._build_debounced_resubscribe_commands(
                        other_affected,
                        reason=f"sid_sequence_gap_before_snapshot_seq_{seq_int}",
                        seq=seq_int,
                        raw_sid=raw_sid,
                    )
                    if t_cand.startswith(ALLOWED_SERIES + "-"):
                        is_act_snap = self._is_active(t_cand)
                        staged_gap_snap = self._append_ws_raw(
                            stream="orderbook_ws",
                            raw_text=raw_text,
                            data=data,
                            ticker=t_cand,
                            ts=ts,
                            ticker_active=is_act_snap,
                        )
                        if is_act_snap:
                            bk_snap = self.books.setdefault(t_cand, OrderBookState(ticker=t_cand))
                            bk_snap.apply_ws_snapshot(msg_obj, seq=seq_int, received_at_utc=ts, envelope=data)
                            if staged_gap_snap is not None:
                                staged_gap_snap["degraded_after_local_apply"] = bool(bk_snap.degraded_gap_detected)
                            self._schedule_or_evaluate_live(t_cand, ts, force=True, is_book_event=True)
                    return rec_cmds

        if msg_type in ("orderbook_snapshot", "orderbook_delta"):
            msg = data.get("msg") or {}
            ticker = str(msg.get("market_ticker", ""))
            if not ticker.startswith(ALLOWED_SERIES + "-"):
                return None
            seq = int(data["seq"])
            is_act = self._is_active(ticker)
            staged_ob = self._append_ws_raw(
                stream="orderbook_ws",
                raw_text=raw_text,
                data=data,
                ticker=ticker,
                ts=ts,
                ticker_active=is_act,
            )
            if not is_act:
                return None
            book = self.books.setdefault(ticker, OrderBookState(ticker=ticker))
            if msg_type == "orderbook_snapshot":
                book.apply_ws_snapshot(msg, seq=seq, received_at_utc=ts, envelope=data)
                if staged_ob is not None:
                    staged_ob["degraded_after_local_apply"] = bool(book.degraded_gap_detected)
                if book.exchange_ts_ms is not None:
                    self._batch_latest_l2_exchange_ms = book.exchange_ts_ms
                    self._batch_latest_l2_recv_utc = ts
                self._schedule_or_evaluate_live(ticker, ts, force=True, is_book_event=True)
                return None

            applied = book.apply_ws_delta(
                msg,
                seq=seq,
                received_at_utc=ts,
                enforce_book_seq=(sid_seq_ok is None),
                envelope=data,
            )
            if staged_ob is not None:
                staged_ob["degraded_after_local_apply"] = bool(book.degraded_gap_detected)
            if not applied:
                return self._build_debounced_resubscribe_commands(
                    [ticker],
                    reason=book.gap_reason or "WebSocket orderbook sequence gap detected",
                    seq=seq,
                    raw_sid=raw_sid,
                )
            if book.exchange_ts_ms is not None:
                self._batch_latest_l2_exchange_ms = book.exchange_ts_ms
                self._batch_latest_l2_recv_utc = ts
            self._schedule_or_evaluate_live(ticker, ts, force=False, is_book_event=True)
            return None

        if msg_type == "trade":
            msg = data.get("msg") or {}
            ticker = str(msg.get("market_ticker") or msg.get("ticker") or "")
            if not ticker.startswith(ALLOWED_SERIES + "-"):
                return None
            self._append_ws_raw(stream="trades_ws", raw_text=raw_text, data=data, ticker=ticker, ts=ts)
            raw_trade_ts = msg.get("ts_ms") if msg.get("ts_ms") is not None else msg.get("ts")
            parsed_trade_dt = parse_utc(raw_trade_ts)
            created_iso = utc_iso(parsed_trade_dt) if parsed_trade_dt is not None else ts
            trade_record = {
                "trade_id": msg["trade_id"],
                "ticker": ticker,
                "created_time": created_iso,
                "received_at_utc": ts,
                "count_fp": msg.get("count_fp") or msg.get("count") or "0",
                "yes_price_dollars": msg.get("yes_price_dollars") or "0",
                "no_price_dollars": msg.get("no_price_dollars") or "0",
                "taker_side": msg.get("taker_side"),
                "taker_outcome_side": msg.get("taker_outcome_side"),
                "taker_book_side": msg.get("taker_book_side"),
                "is_block_trade": msg.get("is_block_trade", False),
            }
            if self._deferred_ws_trades is not None:
                self._deferred_ws_trades.append(trade_record)
            else:
                self.store.insert_public_trades([trade_record], source_mode="ws_trade")
            return None

        if msg_type == "cfbenchmarks_value":
            msg = data.get("msg") or {}
            if msg.get("index_id") == "BRTI":
                parsed = parse_cfbenchmarks_value_message(data, received_at_utc=ts, raw_json_text=raw_text)
                staged_brti = self._append_ws_raw(stream="brti_ws", raw_text=raw_text, data=data, ticker=None, ts=ts)
                if not parsed.get("source_ts_valid"):
                    self._record_throttled_health_event(
                        key="brti_invalid_frame",
                        severity="warning",
                        event_type="brti_invalid_source_ts",
                        message="Rejected BRTI frame failing strict source_ts_ms/finite/skew validation",
                    )
                    return None
                appended = self.brti_ring.append(
                    source_ts_ms=parsed["source_ts_ms"],
                    received_at_utc=ts,
                    value=parsed["value"],
                    avg_60s_value=parsed.get("avg_60s_value"),
                    avg_60s_window_size=parsed.get("avg_60s_window_size"),
                    final_15m_avg_value=parsed.get("final_15m_avg_value"),
                    final_15m_window_size=parsed.get("final_15m_window_size"),
                )
                if not appended:
                    self._record_throttled_health_event(
                        key="brti_ring_rejected",
                        severity="warning",
                        event_type="brti_invalid_source_ts",
                        message="Rejected BRTI frame during ring buffer validation",
                    )
                    return None
                self.store.insert_brti_observation(parsed)
                self.latest_brti = {k: v for k, v in parsed.items() if k not in ("raw", "raw_json")}
                if staged_brti is not None:
                    staged_brti["brti_accepted"] = True
                for act_tkr in tuple(self.active_tickers):
                    self._schedule_or_evaluate_live(act_tkr, ts, force=True, is_book_event=False)
            return None

        if msg_type == "error":
            self._last_error = str(data.get("msg"))
            self.store.record_health_event(
                session_id=self.session_id,
                severity="error",
                event_type="ws_protocol_error",
                source="kalshi_ws",
                message=f"Kalshi WS error: {self._last_error}",
                details={"raw": data},
            )
        return None

    def handle_ws_messages_batch(
        self,
        batch: Sequence[tuple[str, str]],
        *,
        conn_tag: str = "default",
    ) -> list[dict[str, Any]]:
        """Process a micro-batch of (raw_text, received_at_utc) WS frames with batched raw flushes, trade commits, and end-of-batch eval."""
        out_cmds: list[dict[str, Any]] = []
        self._batch_latest_l2_exchange_ms = None
        self._batch_latest_l2_recv_utc = None
        guard = self.raw_writer.batch_guard() if hasattr(self.raw_writer, "batch_guard") else contextlib.nullcontext()
        eval_requests: dict[str, tuple[str, bool, bool]] = {}
        last_l2_idx_by_ticker: dict[str, int] = {}
        for idx_b, (rt_b, _) in enumerate(batch):
            try:
                d_b = json.loads(rt_b)
            except Exception:
                continue
            if isinstance(d_b, dict) and d_b.get("type") in ("orderbook_snapshot", "orderbook_delta"):
                m_b = d_b.get("msg")
                if isinstance(m_b, dict):
                    tk_b = str(m_b.get("market_ticker") or "")
                    if tk_b.startswith(ALLOWED_SERIES + "-"):
                        last_l2_idx_by_ticker[tk_b] = idx_b
        with guard:
            batch_interrupted = False
            self._l2_batch_seq += 1
            self._current_l2_batch_id = self._l2_batch_seq
            self._deferred_ws_trades = []
            self._deferred_eval_requests = eval_requests
            self._staged_raw_ws_writes = []
            self._eval_ran_completed_ns = {}
            self._eval_schedule_trace = {}
            try:
                try:
                    for idx_b, (raw_text, recv_utc) in enumerate(batch):
                        is_boundary = True
                        if last_l2_idx_by_ticker:
                            try:
                                d_cur = json.loads(raw_text)
                            except Exception:
                                d_cur = None
                            if isinstance(d_cur, dict) and d_cur.get("type") in ("orderbook_snapshot", "orderbook_delta"):
                                m_cur = d_cur.get("msg")
                                tk_cur = str(m_cur.get("market_ticker") or "") if isinstance(m_cur, dict) else ""
                                if tk_cur in last_l2_idx_by_ticker:
                                    is_boundary = last_l2_idx_by_ticker[tk_cur] == idx_b
                        self._current_batch_eval_boundary = is_boundary
                        cmd = self.handle_ws_message(raw_text, received_at_utc=recv_utc, conn_tag=conn_tag)
                        if cmd is not None:
                            if isinstance(cmd, list):
                                out_cmds.extend(cmd)
                            else:
                                out_cmds.append(cmd)
                finally:
                    self._current_batch_eval_boundary = None
                    self._deferred_eval_requests = None
                    try:
                        self._flush_deferred_ws_trades()
                    finally:
                        self._deferred_ws_trades = None
                for tkr, (req_ts, req_force, req_is_book) in eval_requests.items():
                    self._maybe_evaluate_live(tkr, req_ts, force=req_force, is_book_event=req_is_book)
            except BaseException:
                batch_interrupted = True
                raise
            finally:
                self._current_l2_batch_id = None
                try:
                    self._flush_staged_raw_ws_writes(batch_interrupted=batch_interrupted)
                finally:
                    self._staged_raw_ws_writes = None
                    self._eval_ran_completed_ns = {}
                    self._eval_schedule_trace = {}
        return out_cmds

    def _clear_conn_seq_state(self, conn_tag: str) -> None:
        for key in [k for k in self._last_seq_by_sid if k[0] == conn_tag]:
            self._last_seq_by_sid.pop(key, None)

    def _refresh_conn_state(self) -> None:
        if self._l2_connected or self._brti_connected:
            self._state = "connected"

    async def _run_brti_loop(self, stop_event: asyncio.Event) -> None:
        """Dedicated low-latency 1-msg/sec CF Benchmarks BRTI socket isolated from L2 delta bursts."""
        backoff = 1.0
        while not stop_event.is_set():
            try:
                assert self.config.kalshi_private_key_path is not None
                assert self.config.kalshi_api_key_id is not None
                pem_bytes = Path(self.config.kalshi_private_key_path).read_bytes()
                headers = sign_ws_handshake(
                    api_key_id=self.config.kalshi_api_key_id,
                    private_key_pem=pem_bytes,
                    ws_url=self.config.kalshi_ws_url,
                )
                async with _NoRedirectConnect(
                    self.config.kalshi_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._brti_connected = True
                    self._refresh_conn_state()
                    backoff = 1.0
                    self.brti_sid = None
                    self._clear_conn_seq_state("brti")
                    await ws.send(
                        json.dumps(
                            {
                                "id": self._next_id(),
                                "cmd": "subscribe",
                                "params": {
                                    "channels": ["cfbenchmarks_value"],
                                    "index_ids": ["BRTI"],
                                },
                            }
                        )
                    )
                    while not stop_event.is_set():
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                            recv_utc = utc_iso()
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw_msg, bytes):
                            raw_msg = raw_msg.decode("utf-8")
                        cmd = self.handle_ws_message(raw_msg, received_at_utc=recv_utc, conn_tag="brti")
                        if cmd is not None:
                            cmds = cmd if isinstance(cmd, list) else [cmd]
                            for single_cmd in cmds:
                                await ws.send(json.dumps(single_cmd))
                        await asyncio.sleep(0)
            except Exception as exc:
                self._brti_connected = False
                if not self._l2_connected:
                    self._state = "reconnecting"
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._record_throttled_health_event(
                    key="ws_brti_reconnect",
                    severity="warning",
                    event_type="ws_reconnect",
                    message=f"BRTI WS reconnect: {self._last_error}",
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)
            finally:
                self._brti_connected = False

    def _request_fresh_l2(self, ticker: str, *, lag_ms: float | None = None) -> None:
        self._refresh_counts["silence" if lag_ms is None else "stale"] += 1
        reason = "ws_l2_silence" if lag_ms is None else "ws_l2_stale_fast_forward"
        self._l2_connected = False
        if not self._brti_connected:
            self._state = "reconnecting"
        self._record_l2_books_cleared(reason=reason)
        self._record_throttled_health_event(
            key=reason, severity="info", event_type=reason, ticker=ticker,
            message=("Requesting a fresh book after a quiet socket" if lag_ms is None else
                     f"Fast-forwarding L2 WebSocket to fresh snapshot after {lag_ms / 1000.0:.2f}s delta backlog"),
            details={"timeout_seconds": self.L2_SILENCE_SECONDS} if lag_ms is None else {"lag_ms": round(lag_ms, 1)},
        )

    def _book_expected(self, ticker: str) -> bool:
        """A closed round has no more prices. Its silence or lag is not a fault."""
        if self.get_active_market_meta is not None:
            meta = self.get_active_market_meta()
            if isinstance(meta, dict) and meta.get("ticker") == ticker:
                self._round_close = (ticker, parse_utc(meta.get("close_time")))
        if self._round_close is None or self._round_close[0] != ticker or self._round_close[1] is None:
            return True
        now = parse_utc(utc_iso())
        return now is None or now < self._round_close[1]

    def _build_snapshot_command(self, ticker: str) -> dict[str, Any] | None:
        """Ask for a new snapshot on the open subscription. The current book keeps its own old timestamp."""
        if self.orderbook_sid is None:
            return None
        self._snapshot_requests += 1
        return {
            "id": self._next_id(),
            "cmd": "update_subscription",
            "params": {"sid": self.orderbook_sid, "action": "get_snapshot", "market_tickers": [ticker]},
        }

    async def _run_l2_loop(self, stop_event: asyncio.Event, get_active_ticker: Any) -> None:
        """Market L2 orderbook_delta + trade socket with micro-batching and stale-backlog fast-forward."""
        backoff = 1.0
        refresh_delay = self.FAST_FORWARD_RECONNECT_BACKOFF_SECONDS
        while not stop_event.is_set():
            ticker = get_active_ticker()
            if not ticker:
                if not self._brti_connected:
                    self._state = "waiting_for_active_ticker"
                await asyncio.sleep(0.5)
                continue
            fast_forwarded = False
            try:
                assert self.config.kalshi_private_key_path is not None
                assert self.config.kalshi_api_key_id is not None
                pem_bytes = Path(self.config.kalshi_private_key_path).read_bytes()
                headers = sign_ws_handshake(
                    api_key_id=self.config.kalshi_api_key_id,
                    private_key_pem=pem_bytes,
                    ws_url=self.config.kalshi_ws_url,
                )
                if not self._brti_connected:
                    self._state = "connecting"
                async with _NoRedirectConnect(
                    self.config.kalshi_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=self.L2_CLOSE_SECONDS,
                ) as ws:
                    self._l2_connected = True
                    self._refresh_conn_state()
                    backoff = 1.0
                    self.orderbook_sid = None
                    self.trade_sid = None
                    self._clear_conn_seq_state("l2")
                    self._record_l2_books_cleared(reason="ws_l2_connect_init")
                    self.active_tickers = {ticker}
                    # A new subscription starts from its own snapshot. The loop below pauses it again if needed.
                    self._paused_tickers.clear()
                    self._pending_initial_tickers = {ticker}
                    self._sid_tickers = {"orderbook_delta": {ticker}, "trade": {ticker}}
                    self._book_expected(ticker)
                    await ws.send(
                        json.dumps(
                            {
                                "id": self._next_id(),
                                "cmd": "subscribe",
                                "params": {
                                    "channels": ["orderbook_delta", "trade"],
                                    "market_tickers": [ticker],
                                },
                            }
                        )
                    )
                    recv_queue: asyncio.Queue[tuple[str | bytes | None, str, BaseException | None]] = asyncio.Queue(
                        maxsize=4096
                    )

                    async def _recv_pump() -> None:
                        pumped_since_yield = 0
                        try:
                            while not stop_event.is_set():
                                incoming = await ws.recv()
                                await recv_queue.put((incoming, utc_iso(), None))
                                pumped_since_yield += 1
                                if pumped_since_yield >= 64:
                                    pumped_since_yield = 0
                                    await asyncio.sleep(0)
                        except asyncio.CancelledError:
                            # A full queue has no consumer during shutdown. Never
                            # enqueue a cancellation on the way out.
                            raise
                        except Exception as pump_exc:
                            await recv_queue.put((None, utc_iso(), pump_exc))

                    pump_task = asyncio.create_task(_recv_pump())
                    stale_l2_batch_streak = 0
                    last_fresh = time.monotonic()
                    clock_for: str | None = ticker
                    snapshot_requested = False
                    snapshot_sent_at = float("-inf")
                    healthy_since = None
                    drain_left: int | None = None
                    drain_until = 0.0
                    try:
                        while not stop_event.is_set():
                            current = get_active_ticker()
                            if current != clock_for:
                                # Each round has its own clock. The old one's silence is not the new one's fault.
                                clock_for = current
                                last_fresh = time.monotonic()
                                stale_l2_batch_streak = 0
                                snapshot_requested = False
                                healthy_since = None
                            if not current:
                                for paused in self.active_tickers:
                                    self.pause(paused)
                            elif current in self._paused_tickers and current in self.active_tickers:
                                resume_cmds = self._build_resume_commands(current)
                                if resume_cmds is not None:
                                    for resume_cmd in resume_cmds:
                                        await ws.send(json.dumps(resume_cmd))
                                    last_fresh = time.monotonic()
                                    stale_l2_batch_streak = 0
                                    snapshot_requested = False
                                    healthy_since = None
                            if (
                                current
                                and current not in self.active_tickers
                                and (self.orderbook_sid is not None or self.trade_sid is not None)
                            ):
                                # Frames already received belong to the round that just ended. Record
                                # them under it before switching, but never let a backlog hold the switch.
                                if drain_left is None:
                                    drain_left = recv_queue.qsize()
                                    drain_until = time.monotonic() + self.ROTATION_DRAIN_SECONDS
                                if drain_left <= 0 or time.monotonic() >= drain_until:
                                    for rot_cmd in self.build_rotation_commands(current):
                                        await ws.send(json.dumps(rot_cmd))
                                    self._book_expected(current)  # Note this round's close while it is known.
                                    drain_left = None
                                    last_fresh = time.monotonic()
                            else:
                                drain_left = None
                            now_m = time.monotonic()
                            quiet_for = now_m - last_fresh
                            if not current:
                                last_fresh = now_m
                            elif recv_queue.empty() and quiet_for >= self.L2_SNAPSHOT_SECONDS:
                                if not self._book_expected(current):
                                    # Between rounds. Start the clock again when prices are due.
                                    last_fresh = now_m
                                elif quiet_for >= self.L2_SILENCE_SECONDS:
                                    fast_forwarded = True
                                    self._request_fresh_l2(current)
                                    break
                                elif (
                                    not snapshot_requested
                                    and current in self.active_tickers
                                    and now_m - snapshot_sent_at >= self.L2_SNAPSHOT_GAP_SECONDS
                                ):
                                    snap_cmd = self._build_snapshot_command(current)
                                    # Without a subscription id nothing was sent, so keep trying.
                                    if snap_cmd is not None:
                                        await ws.send(json.dumps(snap_cmd))
                                        snapshot_requested = True
                                        snapshot_sent_at = now_m
                            try:
                                first_msg, first_ts, first_err = await asyncio.wait_for(
                                    recv_queue.get(), timeout=self.L2_WAKE_SECONDS
                                )
                            except asyncio.TimeoutError:
                                continue
                            if first_err is not None:
                                raise first_err
                            if first_msg is None:
                                continue
                            batch: list[tuple[str, str]] = [
                                (first_msg.decode("utf-8") if isinstance(first_msg, bytes) else first_msg, first_ts)
                            ]
                            pending_err: BaseException | None = None
                            while len(batch) < 128 and not recv_queue.empty():
                                nxt_msg, nxt_ts, nxt_err = recv_queue.get_nowait()
                                if nxt_err is not None:
                                    pending_err = nxt_err
                                    break
                                if nxt_msg is not None:
                                    batch.append(
                                        (nxt_msg.decode("utf-8") if isinstance(nxt_msg, bytes) else nxt_msg, nxt_ts)
                                    )
                            if drain_left is not None:
                                drain_left -= len(batch)
                            out_cmds = self.handle_ws_messages_batch(batch, conn_tag="l2")
                            for single_cmd in out_cmds:
                                await ws.send(json.dumps(single_cmd))
                            if pending_err is not None:
                                raise pending_err

                            # Until the switch is sent, books still belong to the round that ended.
                            # They must not refresh the new round's clock or count against it.
                            if (
                                current in self.active_tickers
                                and self._batch_latest_l2_exchange_ms is not None
                                and self._batch_latest_l2_recv_utc is not None
                            ):
                                checked_at = time.monotonic()
                                recv_dt = parse_utc(self._batch_latest_l2_recv_utc)
                                if recv_dt is not None:
                                    # Include processing time. The reader can be caught up
                                    # on the socket while queued books have already expired.
                                    processed = parse_utc(utc_iso()) or recv_dt
                                    lag_ms = max(recv_dt, processed).timestamp() * 1000 - self._batch_latest_l2_exchange_ms
                                    if lag_ms > self.STALE_L2_FAST_FORWARD_SECONDS * 1000.0:
                                        healthy_since = None
                                        stale_l2_batch_streak += 1
                                        nothing_newer = (
                                            lag_ms >= self.SEVERE_L2_LAG_SECONDS * 1000.0 and recv_queue.empty()
                                        )
                                        if (stale_l2_batch_streak >= 2 or nothing_newer) and self._book_expected(current):
                                            fast_forwarded = True
                                            self._request_fresh_l2(current, lag_ms=lag_ms)
                                            break
                                    else:
                                        stale_l2_batch_streak = 0
                                        # Count from when the book was sent. One that is already a
                                        # second old has used a second of the time allowed.
                                        last_fresh = max(last_fresh, checked_at - max(0.0, lag_ms) / 1000.0)
                                        snapshot_requested = False
                                        if healthy_since is None:
                                            healthy_since = checked_at
                                        elif checked_at - healthy_since >= self.L2_HEALTHY_SECONDS:
                                            refresh_delay = self.FAST_FORWARD_RECONNECT_BACKOFF_SECONDS
                                            backoff = self.HEALTHY_RECONNECT_BACKOFF_SECONDS
                            await asyncio.sleep(0)
                    finally:
                        pump_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await pump_task
                if fast_forwarded and not stop_event.is_set():
                    self._l2_connected = False
                    await asyncio.sleep(refresh_delay)
                    refresh_delay = min(2.4, 2 * refresh_delay)
                    continue
            except Exception as exc:
                self._l2_connected = False
                if not self._brti_connected:
                    self._state = "reconnecting"
                self._record_l2_books_cleared(reason="ws_l2_disconnect")
                self._last_error = f"{type(exc).__name__}: {exc}"
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="ws_reconnect",
                    source="kalshi_ws",
                    message=self._last_error,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)
            finally:
                self._l2_connected = False

    async def run(self, stop_event: asyncio.Event, get_active_ticker: Any) -> None:
        """Maintain dedicated BRTI and L2 authenticated WS sessions when credentials exist."""
        if not self.config.credentials_configured:
            self._state = "disabled_missing_credentials"
            return
        if websockets is None or _NoRedirectConnect is None:
            self._state = "disabled_missing_websockets_dependency"
            self._last_error = "websockets package not installed"
            return

        try:
            tasks = [asyncio.create_task(self._run_l2_loop(stop_event, get_active_ticker))]
            if self.config.ws_enable_brti:
                tasks.append(asyncio.create_task(self._run_brti_loop(stop_event)))
            await asyncio.gather(*tasks)
        finally:
            self._l2_connected = False
            self._brti_connected = False
            self.books.clear()
            if self._state in ("connected", "connecting", "reconnecting"):
                self._state = "stopped"
