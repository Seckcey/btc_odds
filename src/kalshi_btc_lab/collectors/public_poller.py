"""Continuous asynchronous Kalshi KXBTC15M public REST collector and friction auditor."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import time
from typing import Any

from ..analytics import ParquetAnalytics
from ..config import ALLOWED_SERIES, LabConfig
from ..economics import audit_entry_friction
from ..importer import market_payload_to_row
from ..orderbook import OrderBookState
from ..replay import run_recorded_l2_replay
from ..storage import OperationalStore, RawEventWriter
from ..time_utils import parse_utc, utc_iso, utc_now
from .kalshi_http import KalshiPublicClient, parse_series_fee_multiplier

logger = logging.getLogger(__name__)

REST_LIMITATIONS: tuple[str, ...] = (
    "Public REST order-book snapshots miss all intraminute/sub-poll changes and do not reveal queue position.",
    "Kalshi REST orderbook responses carry no exchange event timestamp; true quote age is unknown.",
    "Market metadata updated_time is NOT an order-book quote timestamp.",
    "Sequential REST HTTP responses (markets, orderbook, trades) are NOT an atomic snapshot.",
    "Authenticated WebSockets (orderbook_delta, trade, cfbenchmarks_value:BRTI) require read-only API credentials.",
)


def choose_active_market(markets: list[dict[str, Any]], now_utc: datetime) -> dict[str, Any] | None:
    """Select the current open KXBTC15M market covering now_utc (`open_time <= now < close_time`)."""
    candidates = []
    for market in markets:
        ticker = str(market.get("ticker", ""))
        opened = parse_utc(market.get("open_time"))
        closed = parse_utc(market.get("close_time"))
        if (
            ticker.startswith(ALLOWED_SERIES + "-")
            and market.get("status") in ("active", "open")
            and opened is not None
            and closed is not None
            and opened <= now_utc < closed
        ):
            candidates.append(market)
    return min(candidates, key=lambda item: item["close_time"]) if candidates else None


class PublicRestCollector:
    """Async public REST collector rotating across 15m windows and computing live 3% target friction."""

    def __init__(
        self,
        *,
        config: LabConfig,
        store: OperationalStore,
        raw_writer: RawEventWriter,
        parquet_analytics: ParquetAnalytics,
        session_id: str,
        client: KalshiPublicClient | None = None,
        coordinator: Any | None = None,
        ws_adapter: Any | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.raw_writer = raw_writer
        self.parquet_analytics = parquet_analytics
        self.session_id = session_id
        self.coordinator = coordinator
        self.ws_adapter = ws_adapter
        self.client = client or KalshiPublicClient(
            api_base=config.kalshi_api_base,
            timeout_seconds=config.http_timeout_seconds,
        )
        self._owns_client = client is None

        self.running = False
        self.polls_completed = 0
        self.valid_books_session = 0
        self.errors_session = 0
        self.consecutive_errors = 0
        self.fee_multiplier = "1"
        self.series_metadata: dict[str, Any] | None = None
        self.active_ticker: str | None = None
        self.active_market: dict[str, Any] | None = None
        self.last_poll_started_utc: str | None = None
        self.last_poll_completed_utc: str | None = None
        self.last_poll_monotonic: float | None = None
        self.last_valid_book_utc: str | None = None
        self.latest_book_summary: dict[str, Any] | None = None
        self.latest_friction_yes: dict[str, Any] | None = None
        self.latest_friction_no: dict[str, Any] | None = None
        self.last_error: str | None = None
        self._seen_trade_ids: set[str] = {
            t["trade_id"] for t in store.get_recent_trades(limit=500) if t.get("trade_id")
        }
        self._last_settled_refresh = 0.0
        self._last_parquet_refresh = 0.0
        self._last_series_refresh = 0.0
        self._last_open_markets_mono = 0.0
        self._cached_open_markets: list[dict[str, Any]] = []
        self._compressed_tickers: set[str] = set()

    async def refresh_series_metadata(self) -> None:
        resp = await self.client.get_series()
        if resp["ok"] and isinstance(resp.get("data"), dict):
            self.series_metadata = resp["data"]
            self.fee_multiplier = parse_series_fee_multiplier(resp["data"])
            self.raw_writer.append(
                stream="series_metadata",
                ticker=None,
                payload={"request": {k: v for k, v in resp.items() if k != "data"}, "data": resp["data"]},
                received_at_utc=resp["received_at_utc"],
            )
            self._last_series_refresh = time.monotonic()
        else:
            self.store.record_health_event(
                session_id=self.session_id,
                severity="warning",
                event_type="series_metadata_fetch_failed",
                source="kalshi_series",
                message=str(resp.get("error", "Unknown error fetching KXBTC15M series metadata")),
                details=resp,
            )

    async def refresh_settled_markets(self, *, limit: int = 25) -> int:
        resp = await self.client.get_markets(status="settled", limit=limit)
        if not (resp["ok"] and isinstance(resp.get("data"), dict)):
            self.store.record_health_event(
                session_id=self.session_id,
                severity="warning",
                event_type="settled_markets_fetch_failed",
                source="kalshi_settled_markets",
                message=str(resp.get("error", "Unknown error fetching settled markets")),
            )
            return 0
        markets = resp["data"].get("markets", [])
        rows = [
            market_payload_to_row(m, source_kind="live_collector", fee_multiplier=self.fee_multiplier)
            for m in markets
            if str(m.get("ticker", "")).startswith(ALLOWED_SERIES + "-")
        ]
        updated = self.store.upsert_markets(rows)
        if self.coordinator is not None:
            for m in markets:
                tkr = m.get("ticker")
                res = m.get("result")
                if tkr and res in ("yes", "no"):
                    if hasattr(self.coordinator, "settle_market"):
                        self.coordinator.settle_market(
                            tkr,
                            outcome_yes=(res == "yes"),
                            settled_at_utc=m.get("settlement_ts") or m.get("close_time") or utc_iso(),
                        )
                    else:
                        self.coordinator.broker.settle_market(
                            tkr,
                            outcome_yes=(res == "yes"),
                            settled_at_utc=m.get("settlement_ts") or m.get("close_time") or utc_iso(),
                        )
        self._last_settled_refresh = time.monotonic()
        return updated

    async def poll_once(self) -> dict[str, Any]:
        """Execute one complete public REST poll cycle (markets -> orderbook -> trades)."""
        poll_start = time.monotonic()
        poll_started_utc = utc_iso()
        self.last_poll_started_utc = poll_started_utc
        self.polls_completed += 1
        seq = self.polls_completed

        if (
            seq == 1
            and self.coordinator is not None
            and hasattr(self.coordinator, "refresh_walk_forward_calibration")
        ):
            await asyncio.to_thread(
                self.coordinator.refresh_walk_forward_calibration,
                raw_dir=self.config.raw_dir,
                cache_dir=self.config.parquet_dir,
            )

        if time.monotonic() - self._last_series_refresh > 3600.0 or self.series_metadata is None:
            await self.refresh_series_metadata()

        now_dt = utc_now()
        active_close_dt = parse_utc(self.active_market.get("close_time")) if self.active_market else None
        active_remaining = (active_close_dt - now_dt).total_seconds() if active_close_dt else 0.0
        need_market_refresh = (
            self.active_market is None
            or active_remaining <= 30.0
            or (time.monotonic() - self._last_open_markets_mono) >= 15.0
        )

        selected_market: dict[str, Any] | None = None
        markets_resp_ok = True
        if need_market_refresh:
            markets_resp = await self.client.get_markets(status="open", limit=100)
            markets_resp_ok = bool(markets_resp["ok"])
            if markets_resp_ok and isinstance(markets_resp.get("data"), dict):
                raw_markets = markets_resp["data"].get("markets", [])
                self._cached_open_markets = raw_markets
                self._last_open_markets_mono = time.monotonic()
                live_rows = [
                    market_payload_to_row(m, source_kind="live_collector", fee_multiplier=self.fee_multiplier)
                    for m in raw_markets
                    if str(m.get("ticker", "")).startswith(ALLOWED_SERIES + "-")
                ]
                if live_rows:
                    self.store.upsert_markets(live_rows)
                selected_market = choose_active_market(raw_markets, now_dt)
            else:
                self.errors_session += 1
                self.consecutive_errors += 1
                self.last_error = str(markets_resp.get("error"))
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="error",
                    event_type="open_markets_poll_error",
                    source="kalshi_open_markets",
                    message=self.last_error,
                    details={k: v for k, v in markets_resp.items() if k != "data"},
                )
        else:
            selected_market = choose_active_market(self._cached_open_markets, now_dt)

        rotated = False
        previous_rotated_ticker: str | None = None
        if selected_market:
            ticker = selected_market["ticker"]
            if ticker != self.active_ticker:
                previous = self.active_ticker
                self.active_ticker = ticker
                rotated = previous is not None
                previous_rotated_ticker = previous
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="info",
                    event_type="market_rotation" if rotated else "market_selected",
                    source="collector",
                    ticker=ticker,
                    message=f"Active market set to {ticker}" + (f" (rotated from {previous})" if previous else ""),
                    details={
                        "previous_ticker": previous,
                        "open_time": selected_market.get("open_time"),
                        "close_time": selected_market.get("close_time"),
                        "floor_strike": selected_market.get("floor_strike"),
                    },
                )
            self.active_market = selected_market
        else:
            self.active_market = None
            if markets_resp_ok:
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="no_active_market",
                    source="collector",
                    message="No active KXBTC15M window with open_time <= now_utc < close_time",
                )

        book_resp: dict[str, Any] | None = None
        trades_resp: dict[str, Any] | None = None
        new_trades_inserted = 0
        obs_summary: dict[str, Any] | None = None

        if selected_market:
            ticker = selected_market["ticker"]
            book_resp, trades_resp = await asyncio.gather(
                self.client.get_orderbook(ticker, depth=self.config.orderbook_depth),
                self.client.get_trades(ticker, limit=100),
            )
            assembled_dt = utc_now()
            assembled_utc = utc_iso(assembled_dt)
            close_dt = parse_utc(selected_market.get("close_time"))
            seconds_to_close = (close_dt - assembled_dt).total_seconds() if close_dt else None

            if book_resp["ok"] and isinstance(book_resp.get("data"), dict):
                raw_ref = self.raw_writer.append(
                    stream="orderbook_rest",
                    ticker=ticker,
                    payload={
                        "poll_sequence": seq,
                        "requested_at_utc": book_resp["requested_at_utc"],
                        "received_at_utc": book_resp["received_at_utc"],
                        "latency_ms": book_resp["latency_ms"],
                        "http_headers": book_resp.get("http_headers"),
                        "seconds_to_close": seconds_to_close,
                        "market_floor_strike": selected_market.get("floor_strike"),
                        "data": book_resp["data"],
                    },
                    received_at_utc=book_resp["received_at_utc"],
                )
                book_state = OrderBookState.from_rest_payload(
                    ticker,
                    book_resp["data"],
                    received_at_utc=book_resp["received_at_utc"],
                )
                book_sum = book_state.summary_dict()
                price_ranges = selected_market.get("price_ranges")
                multiplier = Decimal(self.fee_multiplier)
                contracts = self.config.default_audit_contracts
                precision = self.config.balance_precision

                friction_yes = audit_entry_friction(
                    side="yes",
                    asks_ascending=book_state.asks_ascending("yes"),
                    bids_descending=book_state.bids_descending("yes"),
                    contracts=contracts,
                    price_ranges=price_ranges,
                    precision=precision,
                    multiplier=multiplier,
                )
                friction_no = audit_entry_friction(
                    side="no",
                    asks_ascending=book_state.asks_ascending("no"),
                    bids_descending=book_state.bids_descending("no"),
                    contracts=contracts,
                    price_ranges=price_ranges,
                    precision=precision,
                    multiplier=multiplier,
                )

                yes_s = book_sum["yes"]
                no_s = book_sum["no"]
                self.store.insert_book_observation(
                    {
                        "session_id": self.session_id,
                        "ticker": ticker,
                        "source_mode": "rest_snapshot",
                        "poll_sequence": seq,
                        "requested_at_utc": book_resp["requested_at_utc"],
                        "received_at_utc": book_resp["received_at_utc"],
                        "assembled_at_utc": assembled_utc,
                        "latency_ms": book_resp["latency_ms"],
                        "seconds_to_close": seconds_to_close,
                        "usable": book_sum["usable"],
                        "crossed_book": book_sum["crossed_book"],
                        "degraded_gap_detected": book_sum["degraded_gap_detected"],
                        "exchange_ts_available": False,
                        "exchange_ts_ms": None,
                        "yes_bid": yes_s["bid_dollars"],
                        "yes_bid_size": yes_s["bid_size_contracts"],
                        "yes_ask": yes_s["ask_dollars"],
                        "yes_ask_size": yes_s["ask_size_contracts"],
                        "no_bid": no_s["bid_dollars"],
                        "no_bid_size": no_s["bid_size_contracts"],
                        "no_ask": no_s["ask_dollars"],
                        "no_ask_size": no_s["ask_size_contracts"],
                        "spread_yes": yes_s["spread_dollars"],
                        "yes_bid_depth": yes_s["bid_depth_contracts"],
                        "no_bid_depth": no_s["bid_depth_contracts"],
                        "friction_yes": friction_yes,
                        "friction_no": friction_no,
                        "raw_ref": raw_ref,
                    }
                )
                self.latest_book_summary = book_sum
                self.latest_friction_yes = friction_yes
                self.latest_friction_no = friction_no
                if book_sum["usable"]:
                    self.valid_books_session += 1
                    self.last_valid_book_utc = book_resp["received_at_utc"]
                    self.consecutive_errors = 0
                if (book_resp.get("latency_ms") or 0.0) > self.config.stale_after_seconds * 1000.0:
                    self.store.record_health_event(
                        session_id=self.session_id,
                        severity="warning",
                        event_type="slow_rest_poll",
                        source="kalshi_orderbook",
                        ticker=ticker,
                        message=f"Slow REST orderbook latency: {book_resp['latency_ms']} ms",
                    )
                if self.coordinator is not None:
                    live_brti = (
                        getattr(self.ws_adapter, "latest_brti", None)
                        if self.ws_adapter is not None
                        else None
                    )
                    self.coordinator.evaluate_live_tick(
                        market_meta=selected_market,
                        book=book_state,
                        decision_utc=book_resp["received_at_utc"],
                        poll_latency_ms=book_resp.get("latency_ms"),
                        settlement_context=live_brti,
                    )
                obs_summary = book_sum
            else:
                self.errors_session += 1
                self.consecutive_errors += 1
                self.last_error = str(book_resp.get("error"))
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="error",
                    event_type="orderbook_poll_error",
                    source="kalshi_orderbook",
                    ticker=ticker,
                    message=self.last_error,
                    details={k: v for k, v in book_resp.items() if k != "data"},
                )

            if trades_resp["ok"] and isinstance(trades_resp.get("data"), dict):
                raw_trades = trades_resp["data"].get("trades", [])
                unseen = [t for t in raw_trades if t.get("trade_id") not in self._seen_trade_ids]
                if unseen:
                    self.raw_writer.append(
                        stream="trades_rest",
                        ticker=ticker,
                        payload={
                            "requested_at_utc": trades_resp["requested_at_utc"],
                            "received_at_utc": trades_resp["received_at_utc"],
                            "trades": unseen,
                        },
                        received_at_utc=trades_resp["received_at_utc"],
                    )
                    new_trades_inserted = self.store.insert_public_trades(unseen, source_mode="rest_trades")
                    for t in unseen:
                        self._seen_trade_ids.add(t["trade_id"])
                    if len(self._seen_trade_ids) > 10000:
                        self._seen_trade_ids = set(list(self._seen_trade_ids)[-5000:])
            else:
                self.errors_session += 1
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="trades_poll_error",
                    source="kalshi_public_trades",
                    ticker=ticker,
                    message=str(trades_resp.get("error")),
                )

        if rotated and previous_rotated_ticker and previous_rotated_ticker not in self._compressed_tickers:
            await asyncio.to_thread(self.raw_writer.compress_market_raw_files, previous_rotated_ticker)
            self._compressed_tickers.add(previous_rotated_ticker)

        if rotated or (time.monotonic() - self._last_settled_refresh >= self.config.settled_refresh_seconds):
            await self.refresh_settled_markets(limit=20)

        if (
            self._last_parquet_refresh == 0.0 and self.valid_books_session >= 1
        ) or (time.monotonic() - self._last_parquet_refresh >= self.config.parquet_refresh_seconds):
            closed_before = utc_iso(utc_now() - timedelta(seconds=120))
            for closed_ticker in self.store.get_closed_observed_tickers(closed_before):
                if closed_ticker != self.active_ticker and closed_ticker not in self._compressed_tickers:
                    await asyncio.to_thread(self.raw_writer.compress_market_raw_files, closed_ticker)
                    self._compressed_tickers.add(closed_ticker)
            await asyncio.to_thread(self.raw_writer.compress_prior_global_files, utc_iso()[:10])
            await asyncio.to_thread(self.parquet_analytics.export_all, self.store)
            await asyncio.to_thread(
                run_recorded_l2_replay,
                store=self.store,
                raw_dir=self.config.raw_dir,
                cache_dir=self.config.parquet_dir,
            )
            if self.coordinator is not None and hasattr(self.coordinator, "refresh_walk_forward_calibration"):
                await asyncio.to_thread(
                    self.coordinator.refresh_walk_forward_calibration,
                    raw_dir=self.config.raw_dir,
                    cache_dir=self.config.parquet_dir,
                )
            self._last_parquet_refresh = time.monotonic()

        self.last_poll_completed_utc = utc_iso()
        self.last_poll_monotonic = time.monotonic()
        elapsed_ms = round((self.last_poll_monotonic - poll_start) * 1000.0, 2)
        return {
            "poll_sequence": seq,
            "active_ticker": self.active_ticker,
            "book_usable": bool(obs_summary and obs_summary.get("usable")),
            "new_trades_inserted": new_trades_inserted,
            "elapsed_ms": elapsed_ms,
        }

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Run continuous collection until stop_event is set."""
        self.running = True
        try:
            while not stop_event.is_set():
                loop_start = time.monotonic()
                try:
                    await self.poll_once()
                except Exception as exc:  # pragma: no cover - defensive runtime guard
                    self.errors_session += 1
                    self.consecutive_errors += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    logger.exception("Unhandled collector loop error")
                    self.store.record_health_event(
                        session_id=self.session_id,
                        severity="error",
                        event_type="collector_loop_exception",
                        source="collector",
                        ticker=self.active_ticker,
                        message=self.last_error,
                    )
                backoff = (
                    min(30.0, self.config.poll_interval_seconds * (2 ** min(self.consecutive_errors, 4)))
                    if self.consecutive_errors > 0
                    else self.config.poll_interval_seconds
                )
                sleep_seconds = max(0.1, backoff - (time.monotonic() - loop_start))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.running = False
            if self._owns_client:
                await self.client.aclose()
