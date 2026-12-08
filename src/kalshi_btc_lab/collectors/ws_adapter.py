"""Authenticated read-only Kalshi WebSocket adapter (orderbook_delta, trade, cfbenchmarks_value).

Remains cleanly disabled unless KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH are configured.
Never transmits private keys or logs key contents.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlsplit

from ..config import ALLOWED_SERIES, LabConfig
from ..orderbook import OrderBookState
from ..storage import OperationalStore, RawEventWriter
from ..time_utils import parse_utc, utc_iso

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
except ImportError:  # pragma: no cover
    websockets = None


def sign_ws_handshake(
    *,
    api_key_id: str,
    private_key_pem: bytes,
    ws_url: str,
    timestamp_ms: int | None = None,
) -> dict[str, str]:
    """Generate Kalshi WebSocket handshake auth headers (`timestamp + 'GET' + path`)."""
    if serialization is None:
        raise RuntimeError("cryptography package is required for authenticated Kalshi WebSocket signing")
    ts_ms = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    ws_path = urlsplit(ws_url).path or "/trade-api/ws/v2"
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


def parse_cfbenchmarks_value_message(
    envelope: dict[str, Any],
    *,
    received_at_utc: str,
) -> dict[str, Any]:
    """Parse a Kalshi `cfbenchmarks_value` frame keeping trailing and 15m final averages distinct."""
    msg = envelope.get("msg") or {}
    index_id = str(msg["index_id"])
    raw_data_str = msg.get("data")
    inner_data = json.loads(raw_data_str) if isinstance(raw_data_str, str) else (raw_data_str or {})
    source_ts_ms = int(inner_data.get("time") or msg.get("received_at") or 0)
    value_str = str(inner_data["value"])

    avg_60s = msg.get("avg_60s_data") or {}
    final_15m = msg.get("last_60s_windowed_average_15min") or {}
    return {
        "index_id": index_id,
        "source_ts_ms": source_ts_ms,
        "received_at_utc": received_at_utc,
        "value": value_str,
        "avg_60s_value": str(avg_60s["value"]) if avg_60s.get("value") is not None else None,
        "avg_60s_window_size": int(avg_60s["window_size"]) if avg_60s.get("window_size") is not None else None,
        "final_15m_avg_value": str(final_15m["value"]) if final_15m.get("value") is not None else None,
        "final_15m_window_size": (
            int(final_15m["window_size"]) if final_15m.get("window_size") is not None else None
        ),
        "channel": str(envelope.get("type", "cfbenchmarks_value")),
        "raw": envelope,
    }


class KalshiWebSocketAdapter:
    """Configurable read-only WebSocket streaming adapter for orderbook_delta, trade, and BRTI."""

    def __init__(
        self,
        config: LabConfig,
        store: OperationalStore,
        raw_writer: RawEventWriter,
        session_id: str,
    ) -> None:
        self.config = config
        self.store = store
        self.raw_writer = raw_writer
        self.session_id = session_id
        self.books: dict[str, OrderBookState] = {}
        self.active_tickers: set[str] = set()
        self.orderbook_sid: int | None = None
        self.trade_sid: int | None = None
        self.brti_sid: int | None = None
        self.latest_brti: dict[str, Any] | None = None
        self._cmd_id = 0
        self._state = "disabled_missing_credentials" if not config.credentials_configured else "ready"
        self._last_error: str | None = None
        self._messages_received = 0
        self._last_message_utc: str | None = None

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
        expired = sorted(t for t in self.active_tickers if t != new_ticker)
        commands: list[dict[str, Any]] = []
        for sid in (self.orderbook_sid, self.trade_sid):
            if sid is None:
                continue
            if expired:
                commands.append(
                    {
                        "id": self._next_id(),
                        "cmd": "update_subscription",
                        "params": {
                            "sid": sid,
                            "action": "delete_markets",
                            "market_tickers": expired,
                        },
                    }
                )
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
        for old_t in expired:
            self.books.pop(old_t, None)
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

    def handle_ws_message(self, raw_text: str, *, received_at_utc: str | None = None) -> dict[str, Any] | None:
        """Process one incoming WS JSON message; return an optional recovery command to send."""
        ts = received_at_utc or utc_iso()
        data = json.loads(raw_text)
        msg_type = data.get("type")
        self._messages_received += 1
        self._last_message_utc = ts

        if msg_type == "subscribed":
            msg = data.get("msg") or {}
            channel = msg.get("channel")
            sid_val = data.get("sid") if data.get("sid") is not None else msg.get("sid")
            if channel == "orderbook_delta":
                self.orderbook_sid = sid_val
            elif channel == "trade":
                self.trade_sid = sid_val
            elif channel == "cfbenchmarks_value":
                self.brti_sid = sid_val
            return None

        if msg_type in ("orderbook_snapshot", "orderbook_delta"):
            msg = data.get("msg") or {}
            ticker = str(msg.get("market_ticker", ""))
            if not ticker.startswith(ALLOWED_SERIES + "-"):
                return None
            seq = int(data["seq"])
            self.raw_writer.append(
                stream="orderbook_ws",
                ticker=ticker,
                payload={"ws_message": data},
                received_at_utc=ts,
            )
            if self.active_tickers and ticker not in self.active_tickers:
                return None
            book = self.books.setdefault(ticker, OrderBookState(ticker=ticker))
            if msg_type == "orderbook_snapshot":
                book.apply_ws_snapshot(msg, seq=seq, received_at_utc=ts)
                return None
            applied = book.apply_ws_delta(msg, seq=seq, received_at_utc=ts)
            if not applied:
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="ws_orderbook_sequence_gap",
                    source="kalshi_ws",
                    ticker=ticker,
                    message=book.gap_reason or "WebSocket orderbook sequence gap detected",
                    details={"seq": seq, "sid": data.get("sid")},
                )
                if self.orderbook_sid is not None:
                    return {
                        "id": self._next_id(),
                        "cmd": "update_subscription",
                        "params": {
                            "sid": self.orderbook_sid,
                            "action": "get_snapshot",
                            "market_tickers": [ticker],
                        },
                    }
            return None

        if msg_type == "trade":
            msg = data.get("msg") or {}
            ticker = str(msg.get("market_ticker") or msg.get("ticker") or "")
            if not ticker.startswith(ALLOWED_SERIES + "-"):
                return None
            self.raw_writer.append(
                stream="trades_ws",
                ticker=ticker,
                payload={"ws_message": data},
                received_at_utc=ts,
            )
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
            self.store.insert_public_trades([trade_record], source_mode="ws_trade")
            return None

        if msg_type == "cfbenchmarks_value":
            msg = data.get("msg") or {}
            if msg.get("index_id") == "BRTI":
                parsed = parse_cfbenchmarks_value_message(data, received_at_utc=ts)
                self.raw_writer.append(
                    stream="brti_ws",
                    ticker=None,
                    payload={"ws_message": data},
                    received_at_utc=ts,
                )
                self.store.insert_brti_observation(parsed)
                self.latest_brti = {k: v for k, v in parsed.items() if k != "raw"}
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

    async def run(self, stop_event: asyncio.Event, get_active_ticker: Any) -> None:
        """Maintain authenticated WS session when credentials exist; return immediately otherwise."""
        if not self.config.credentials_configured:
            self._state = "disabled_missing_credentials"
            return
        if websockets is None:
            self._state = "disabled_missing_websockets_dependency"
            self._last_error = "websockets package not installed"
            return

        backoff = 1.0
        while not stop_event.is_set():
            ticker = get_active_ticker()
            if not ticker:
                self._state = "waiting_for_active_ticker"
                await asyncio.sleep(1.0)
                continue
            try:
                assert self.config.kalshi_private_key_path is not None
                assert self.config.kalshi_api_key_id is not None
                pem_bytes = Path(self.config.kalshi_private_key_path).read_bytes()
                headers = sign_ws_handshake(
                    api_key_id=self.config.kalshi_api_key_id,
                    private_key_pem=pem_bytes,
                    ws_url=self.config.kalshi_ws_url,
                )
                self._state = "connecting"
                async with websockets.connect(
                    self.config.kalshi_ws_url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._state = "connected"
                    backoff = 1.0
                    self.orderbook_sid = None
                    self.trade_sid = None
                    self.brti_sid = None
                    self.books.clear()
                    self.active_tickers = {ticker}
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
                    if self.config.ws_enable_brti:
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
                        current = get_active_ticker()
                        if (
                            current
                            and current not in self.active_tickers
                            and (self.orderbook_sid is not None or self.trade_sid is not None)
                        ):
                            for rot_cmd in self.build_rotation_commands(current):
                                await ws.send(json.dumps(rot_cmd))
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw_msg, bytes):
                            raw_msg = raw_msg.decode("utf-8")
                        cmd = self.handle_ws_message(raw_msg)
                        if cmd is not None:
                            await ws.send(json.dumps(cmd))
            except Exception as exc:
                self._state = "reconnecting"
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
