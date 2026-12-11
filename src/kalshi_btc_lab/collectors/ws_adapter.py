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


def _valid_optional_pos_float_str(raw: Any) -> tuple[bool, str | None]:
    if raw is None or raw == "":
        return True, None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return False, None
    if not math.isfinite(val) or val <= 0.0:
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


class KalshiWebSocketAdapter:
    """Configurable read-only WebSocket streaming adapter for orderbook_delta, trade, and BRTI."""

    GAP_RECOVERY_DEBOUNCE_SECONDS = 2.0
    LIVE_EVAL_MIN_INTERVAL_SECONDS = 0.25
    ERROR_EVENT_THROTTLE_SECONDS = 60.0
    STALE_L2_FAST_FORWARD_SECONDS = 3.5
    FAST_FORWARD_RECONNECT_BACKOFF_SECONDS = 0.15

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
        self._batch_latest_l2_exchange_ms: int | None = None
        self._batch_latest_l2_recv_utc: str | None = None

    def _append_ws_raw(self, *, stream: str, raw_text: str, data: dict[str, Any], ticker: str | None, ts: str) -> None:
        if hasattr(self.raw_writer, "append_raw_ws_json"):
            self.raw_writer.append_raw_ws_json(
                stream=stream,
                raw_json_text=raw_text,
                parsed_fallback=data,
                ticker=ticker,
                received_at_utc=ts,
            )
        else:
            self.raw_writer.append(
                stream=stream,
                ticker=ticker,
                payload={"ws_message": data},
                received_at_utc=ts,
            )

    def _flush_deferred_ws_trades(self) -> None:
        if self._deferred_ws_trades:
            pending = list(self._deferred_ws_trades)
            self._deferred_ws_trades.clear()
            self.store.insert_public_trades(pending, source_mode="ws_trade")

    def _hydrate_brti_ring(self) -> None:
        """Hydrate only cryptographically/structurally verified BRTI rows whose raw_json matches stored source_ts_ms."""
        if not hasattr(self.store, "get_recent_brti_observations"):
            return
        for row in self.store.get_recent_brti_observations(limit=2400):
            try:
                if row.get("index_id") != "BRTI" or row.get("channel") != "cfbenchmarks_value":
                    continue
                raw_j = row.get("raw_json")
                if not isinstance(raw_j, str) or len(raw_j) <= 10:
                    continue
                env = json.loads(raw_j)
                if not isinstance(env, dict):
                    continue
                parsed = parse_cfbenchmarks_value_message(
                    env,
                    received_at_utc=str(row["received_at_utc"]),
                    raw_json_text=raw_j,
                )
                if not parsed["source_ts_valid"] or parsed["source_ts_ms"] is None:
                    continue
                if int(parsed["source_ts_ms"]) != int(row["source_ts_ms"]):
                    continue
                if abs(float(parsed["value"]) - float(row["value"])) > 1e-6:
                    continue
                self.brti_ring.append(
                    source_ts_ms=parsed["source_ts_ms"],
                    received_at_utc=str(row["received_at_utc"]),
                    value=parsed["value"],
                    avg_60s_value=parsed.get("avg_60s_value"),
                    avg_60s_window_size=parsed.get("avg_60s_window_size"),
                    final_15m_avg_value=parsed.get("final_15m_avg_value"),
                    final_15m_window_size=parsed.get("final_15m_window_size"),
                )
            except Exception:
                continue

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
        return [
            {
                "id": self._next_id(),
                "cmd": "update_subscription",
                "params": {
                    "sid": target_sid,
                    "action": "delete_markets",
                    "market_tickers": due_tickers,
                },
            },
            {
                "id": self._next_id(),
                "cmd": "update_subscription",
                "params": {
                    "sid": target_sid,
                    "action": "add_markets",
                    "market_tickers": due_tickers,
                },
            },
        ]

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
        try:
            mkt = self.get_active_market_meta()
            if not isinstance(mkt, dict) or mkt.get("ticker") != ticker:
                return
            book = self.books.get(ticker)
            if book is None or not book.is_usable or book.crossed_book:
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
            within_coalesce_window = (now_m - self._last_eval_mono.get(ticker, 0.0)) < self.LIVE_EVAL_MIN_INTERVAL_SECONDS
            if not force and within_coalesce_window:
                # Cheap O(1) due-order execution check without running full 28ms SQLite feature scoring on 1ms bursts
                if self.coordinator.broker.has_active_orders and is_book_event:
                    fill_events = self.coordinator.process_book_arrival_only(book.immutable_copy(), decision_utc)
                    if not fill_events:
                        return
                else:
                    return
            elif not force and top_sig == self._last_top_quote.get(ticker) and not self.coordinator.broker.has_active_orders:
                return

            self._flush_deferred_ws_trades()
            self._last_top_quote[ticker] = top_sig
            self._last_eval_mono[ticker] = now_m
            self.coordinator.evaluate_live_tick(
                market_meta=mkt,
                book=book.immutable_copy(),
                decision_utc=decision_utc,
                settlement_context=self.latest_brti,
                brti_ring=self.brti_ring,
                is_book_event=is_book_event,
            )
            self._last_eval_mono[ticker] = time.monotonic()
        except Exception as exc:
            logger.exception("Isolated coordinator evaluation exception inside WS adapter: %s", exc)
            self._record_throttled_health_event(
                key="ws_coordinator_eval_error",
                severity="error",
                event_type="ws_coordinator_eval_error",
                ticker=ticker,
                message=f"Coordinator evaluation exception isolated from WebSocket stream: {type(exc).__name__}: {exc}",
            )

    def _schedule_or_evaluate_live(
        self,
        ticker: str,
        decision_utc: str,
        *,
        force: bool = False,
        is_book_event: bool = True,
    ) -> None:
        if self._deferred_eval_requests is not None:
            if (
                is_book_event
                and self.coordinator is not None
                and self.coordinator.broker.has_active_orders
            ):
                bk = self.books.get(ticker)
                if bk is not None and bk.is_usable and not bk.crossed_book:
                    fill_events = self.coordinator.process_book_arrival_only(bk.immutable_copy(), decision_utc)
                    if fill_events:
                        force = True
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
            elif seq_int == prev_seq:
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
            if sid_seq_ok is False and is_ob_sid:
                msg_obj = data.get("msg") or {}
                t_cand = str(msg_obj.get("market_ticker") or "")
                if msg_type != "orderbook_snapshot":
                    if t_cand.startswith(ALLOWED_SERIES + "-"):
                        self._append_ws_raw(stream="orderbook_ws", raw_text=raw_text, data=data, ticker=t_cand, ts=ts)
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
                        self._append_ws_raw(stream="orderbook_ws", raw_text=raw_text, data=data, ticker=t_cand, ts=ts)
                        if not self.active_tickers or t_cand in self.active_tickers:
                            bk_snap = self.books.setdefault(t_cand, OrderBookState(ticker=t_cand))
                            bk_snap.apply_ws_snapshot(msg_obj, seq=seq_int, received_at_utc=ts, envelope=data)
                            self._schedule_or_evaluate_live(t_cand, ts, force=True, is_book_event=True)
                    return rec_cmds

        if msg_type in ("orderbook_snapshot", "orderbook_delta"):
            msg = data.get("msg") or {}
            ticker = str(msg.get("market_ticker", ""))
            if not ticker.startswith(ALLOWED_SERIES + "-"):
                return None
            seq = int(data["seq"])
            self._append_ws_raw(stream="orderbook_ws", raw_text=raw_text, data=data, ticker=ticker, ts=ts)
            if self.active_tickers and ticker not in self.active_tickers:
                return None
            book = self.books.setdefault(ticker, OrderBookState(ticker=ticker))
            if msg_type == "orderbook_snapshot":
                book.apply_ws_snapshot(msg, seq=seq, received_at_utc=ts, envelope=data)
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
                self._append_ws_raw(stream="brti_ws", raw_text=raw_text, data=data, ticker=None, ts=ts)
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
        with guard:
            self._deferred_ws_trades = []
            self._deferred_eval_requests = eval_requests
            try:
                for raw_text, recv_utc in batch:
                    cmd = self.handle_ws_message(raw_text, received_at_utc=recv_utc, conn_tag=conn_tag)
                    if cmd is not None:
                        if isinstance(cmd, list):
                            out_cmds.extend(cmd)
                        else:
                            out_cmds.append(cmd)
            finally:
                self._deferred_eval_requests = None
                try:
                    self._flush_deferred_ws_trades()
                finally:
                    self._deferred_ws_trades = None
        for tkr, (req_ts, req_force, req_is_book) in eval_requests.items():
            self._maybe_evaluate_live(tkr, req_ts, force=req_force, is_book_event=req_is_book)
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

    async def _run_l2_loop(self, stop_event: asyncio.Event, get_active_ticker: Any) -> None:
        """Market L2 orderbook_delta + trade socket with micro-batching and stale-backlog fast-forward."""
        backoff = 1.0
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
                ) as ws:
                    self._l2_connected = True
                    self._refresh_conn_state()
                    backoff = 1.0
                    self.orderbook_sid = None
                    self.trade_sid = None
                    self._clear_conn_seq_state("l2")
                    self.books.clear()
                    self.active_tickers = {ticker}
                    self._pending_initial_tickers = {ticker}
                    self._sid_tickers = {"orderbook_delta": {ticker}, "trade": {ticker}}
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
                        except BaseException as pump_exc:
                            await recv_queue.put((None, utc_iso(), pump_exc))

                    pump_task = asyncio.create_task(_recv_pump())
                    stale_l2_batch_streak = 0
                    try:
                        while not stop_event.is_set():
                            current = get_active_ticker()
                            if (
                                current
                                and current not in self.active_tickers
                                and (self.orderbook_sid is not None or self.trade_sid is not None)
                            ):
                                for rot_cmd in self.build_rotation_commands(current):
                                    await ws.send(json.dumps(rot_cmd))
                            try:
                                first_msg, first_ts, first_err = await asyncio.wait_for(recv_queue.get(), timeout=1.0)
                            except asyncio.TimeoutError:
                                stale_l2_batch_streak = 0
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
                            out_cmds = self.handle_ws_messages_batch(batch, conn_tag="l2")
                            for single_cmd in out_cmds:
                                await ws.send(json.dumps(single_cmd))
                            if pending_err is not None:
                                raise pending_err

                            if (
                                self._batch_latest_l2_exchange_ms is not None
                                and self._batch_latest_l2_recv_utc is not None
                            ):
                                recv_dt = parse_utc(self._batch_latest_l2_recv_utc)
                                if recv_dt is not None:
                                    lag_ms = recv_dt.timestamp() * 1000.0 - float(self._batch_latest_l2_exchange_ms)
                                    if lag_ms > self.STALE_L2_FAST_FORWARD_SECONDS * 1000.0:
                                        stale_l2_batch_streak += 1
                                        if stale_l2_batch_streak >= 2:
                                            fast_forwarded = True
                                            self.books.clear()
                                            self._record_throttled_health_event(
                                                key="ws_l2_stale_fast_forward",
                                                severity="info",
                                                event_type="ws_l2_stale_fast_forward",
                                                ticker=current or ticker,
                                                message=f"Fast-forwarding L2 WebSocket to fresh snapshot after {lag_ms / 1000.0:.2f}s delta backlog",
                                                details={"lag_ms": round(lag_ms, 1)},
                                            )
                                            break
                                    else:
                                        stale_l2_batch_streak = 0
                            await asyncio.sleep(0)
                    finally:
                        pump_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await pump_task
                if fast_forwarded and not stop_event.is_set():
                    self._l2_connected = False
                    await asyncio.sleep(self.FAST_FORWARD_RECONNECT_BACKOFF_SECONDS)
                    continue
            except Exception as exc:
                self._l2_connected = False
                if not self._brti_connected:
                    self._state = "reconnecting"
                self.books.clear()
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
