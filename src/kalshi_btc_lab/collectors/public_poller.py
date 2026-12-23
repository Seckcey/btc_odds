"""Continuous asynchronous Kalshi KXBTC15M public REST collector and friction auditor."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import time
from typing import Any

from ..analytics import ParquetAnalytics, verify_or_promote_parquet_partition
from ..config import ALLOWED_SERIES, LabConfig
from ..economics import audit_entry_friction
from ..importer import market_payload_to_row
from ..orderbook import OrderBookState
from ..paper_broker import PaperBroker
from ..replay import run_recorded_l2_replay
from ..storage import (
    OperationalStore,
    RawEventWriter,
    _sanitize_nonfinite_json,
    is_terminal_settled_market_row,
)
from ..time_utils import parse_utc, utc_iso, utc_now
from .kalshi_http import (
    KalshiPublicClient,
    has_explicit_series_fee_multiplier,
    parse_series_fee_multiplier,
)
from .rollover import (
    ACTIVE,
    REJECTED,
    ROUND,
    WAITING,
    RoundRollover,
    answered_market,
    read_round,
    round_start,
    withheld_until,
)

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
    """Async public REST collector rotating across 15m windows and computing live target friction."""

    # The practice readers may still be finishing a closed round. Sealing its book
    # file at once would look like a break in the feed.
    SEAL_GRACE_SECONDS = 20.0
    DIRECT_CHECK_SECONDS = 3.0
    LIST_REFRESH_SECONDS = 15.0
    # A round can open before its strike is published. Look again sooner until it is.
    STRIKE_REFRESH_SECONDS = 5.0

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
        self._shutting_down = False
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
        recent_init = [t["trade_id"] for t in store.get_recent_trades(limit=500) if t.get("trade_id")]
        self._seen_trade_fifo: deque[str] = deque(reversed(recent_init))
        self._seen_trade_ids: set[str] = set(recent_init)
        self._last_settled_refresh = 0.0
        self._last_parquet_refresh = 0.0
        self._last_series_refresh = 0.0
        self._last_open_markets_mono = 0.0
        self._cached_open_markets: list[dict[str, Any]] = []
        self._compressed_tickers: set[str] = set()
        self._maintenance_task: asyncio.Task[None] | None = None
        self._pending_full_maintenance = False
        self._direct_market: dict[str, Any] | None = None
        self._rotation_unserved = False
        self._retired: dict[str, float] = {}
        # Rounds a direct lookup reported as paused, with their closing times.
        # Only another direct lookup can bring one back. A cached or late list cannot.
        # The last active round stays here past its close, until another round replaces it.
        self._suppressed: dict[str, datetime] = {}
        # A book requested before a pause must not count as current after it, so captures carry this count.
        self._pauses = 0
        self._captures: dict[tuple[str, int], asyncio.Task[tuple[dict[str, Any] | None, int]]] = {}
        self._captures_done = 0
        self._last_capture: tuple[tuple[str, int], int, dict[str, Any]] | None = None
        self.rollover = RoundRollover(
            lambda: self.client,
            current=self._current_market,
            activate=self._open_confirmed_round,
            withhold=self._suppress,
        )
        if isinstance(self.client, KalshiPublicClient):
            self.client.held = self.rollover.held

    async def _send(self, call: Any, *args: Any, **kwargs: Any) -> Any:
        """Make one request unless Kalshi's rate limit is still running. Any reply can start or extend it."""
        wait = self.rollover.held()
        if wait > 0:
            return dict(ok=False, http_status=None, data=None, http_headers={}, latency_ms=None, requested_at_utc=None,
                        received_at_utc=None, error=f"Not sent. The rate limit has {wait:.1f} s left")
        resp = await call(*args, **kwargs)
        self.rollover.note(resp)
        return resp

    def _is_suppressed(self, ticker: Any) -> bool:
        return ticker in self._suppressed or ticker in self.rollover.rejected

    def _current_market(self, now: datetime) -> dict[str, Any] | None:
        market = self.active_market
        if not market or self._is_suppressed(market.get("ticker")):
            return None
        return choose_active_market([market], now)

    @property
    def live_market(self) -> dict[str, Any] | None:
        """The round that may be evaluated right now. None as soon as it closes or is paused."""
        return self._current_market(utc_now())

    @property
    def live_ticker(self) -> str | None:
        """The round to stream. The last one stays until the next is confirmed, unless it was paused."""
        return None if self._is_suppressed(self.active_ticker) else self.active_ticker

    def _clear_book_view(self) -> None:
        self.latest_book_summary = self.latest_friction_yes = self.latest_friction_no = None

    def _suppress(self, ticker: str, status: str | None, until: datetime) -> None:
        """Stop using a round at once: here, in the WebSocket stream and for everything that reads the saved market.

        No status means that the round's details contradicted it.
        """
        repeated = ticker in self._suppressed
        self._suppressed[ticker] = max(until, self._suppressed.get(ticker, until))
        if self._direct_market is not None and self._direct_market["ticker"] == ticker:
            self._direct_market = None
        if self.active_ticker == ticker:
            self.active_market = None
            self._clear_book_view()
        if hasattr(self.ws_adapter, "pause"):
            self.ws_adapter.pause(ticker)
        self._mark_not_active(ticker, status)
        if repeated:
            return
        self._pauses += 1
        self.store.record_health_event(
            session_id=self.session_id,
            severity="warning",
            event_type="round_suspended",
            source="collector",
            ticker=ticker,
            message=f"{ticker} is no longer confirmed as active",
        )

    def _mark_not_active(self, ticker: str, status: str | None) -> None:
        """Change only the saved status, and only from active. The practice readers choose their round by it."""
        saved = self.store.get_market(ticker)
        if saved is None or saved["status"] not in ("active", "open"):
            return
        kept = {k: saved[k] for k in ("ticker", "fee_multiplier", "source_kind", "anomaly_flags_json")}
        self.store.upsert_markets([kept | {"status": status or "unconfirmed"}])

    def _with_known(self, market: dict[str, Any]) -> dict[str, Any]:
        """Fill gaps in a newer reply with what an earlier one said about the same market."""
        for known in (self.active_market, self._direct_market):
            if known and known.get("ticker") == market["ticker"]:
                return {**known, **{k: v for k, v in market.items() if v not in (None, "")}}
        return market

    def _select_round(self, market: dict[str, Any]) -> None:
        """Make one validated, currently open market active. Shared by the open list and direct lookups."""
        ticker = market["ticker"]
        if ticker != self.active_ticker:
            previous = self.active_ticker
            self.active_ticker = ticker
            self._clear_book_view()
            if previous is not None:
                self._rotation_unserved = True
                # A one-off poll has no readers beside it, so its files can be sealed at once.
                self._retired[previous] = time.monotonic() + (self.SEAL_GRACE_SECONDS if self.running else 0.0)
            self.store.record_health_event(
                session_id=self.session_id,
                severity="info",
                event_type="market_rotation" if previous is not None else "market_selected",
                source="collector",
                ticker=ticker,
                message=f"Active market set to {ticker}" + (f" (rotated from {previous})" if previous else ""),
                details={
                    "previous_ticker": previous,
                    "open_time": market.get("open_time"),
                    "close_time": market.get("close_time"),
                    "floor_strike": market.get("floor_strike"),
                },
            )
        self.active_market = market

    def _store_live_market(self, market: dict[str, Any]) -> None:
        self.store.upsert_markets(
            [market_payload_to_row(market, source_kind="live_collector", fee_multiplier=self.fee_multiplier)]
        )

    def _store_open_list(self, markets: list[dict[str, Any]], selected: dict[str, Any] | None) -> None:
        """Save the open list without letting a late copy undo what a direct lookup or settlement showed."""
        now = utc_now()
        rows = []
        for market in markets:
            ticker = str(market.get("ticker", ""))
            if not ticker.startswith(ALLOWED_SERIES + "-") or self._is_suppressed(ticker):
                continue
            if selected is not None and ticker == selected["ticker"]:
                market = selected
            else:
                closes = parse_utc(market.get("close_time"))
                if closes is not None and closes <= now and is_terminal_settled_market_row(self.store.get_market(ticker)):
                    continue
            rows.append(market_payload_to_row(market, source_kind="live_collector", fee_multiplier=self.fee_multiplier))
        if rows:
            self.store.upsert_markets(rows)

    async def _open_confirmed_round(self, market: dict[str, Any]) -> None:
        """Start a round that a direct lookup confirmed before the open list showed it."""
        market = self._with_known(market)
        self._store_live_market(market)
        self._suppressed.pop(market["ticker"], None)
        self._direct_market = market
        self._select_round(market)
        captures_before = self._captures_done
        opened = parse_utc(market["open_time"])
        self.store.record_health_event(
            session_id=self.session_id,
            severity="info",
            event_type="round_confirmed_directly",
            source="collector",
            ticker=market["ticker"],
            message=f"Confirmed {market['ticker']} directly",
            details={"seconds_after_open": round((utc_now() - opened).total_seconds(), 3) if opened else None},
        )
        # The readers start once a new book is on record. The normal poll may be busy elsewhere.
        for delay in (0.0, 1.0, 2.0):
            if delay:
                await asyncio.sleep(delay)
            live = self.live_market
            if live is None or live["ticker"] != market["ticker"] or self.rollover.held() > 0:
                return
            summary, _ = await self._capture_round(live, self.polls_completed, since=captures_before)
            if summary is not None:
                return

    async def _keep_confirmed_round(
        self, listed: dict[str, Any] | None, *, refreshed: bool
    ) -> dict[str, Any] | None:
        """Do not let a list that has not caught up undo a round confirmed directly."""
        now = utc_now()
        self._suppressed = {
            ticker: closes for ticker, closes in self._suppressed.items() if closes > now or ticker == self.active_ticker
        }
        if self._direct_market is not None and choose_active_market([self._direct_market], now) is None:
            self._direct_market = None
        direct = self._direct_market
        if direct is None:
            return self._usable_round(listed, now)
        if listed is not None and listed.get("ticker") == direct["ticker"] and all(
            parse_utc(listed.get(k)) == parse_utc(direct[k]) for k in ("open_time", "close_time")
        ):
            self._direct_market = self._with_known(listed)
            return self._direct_market
        if not refreshed or self.rollover.held() > 0:
            return direct
        # A fresh list without this round may be late, or the round may have been paused. Ask about it directly.
        ticker = direct["ticker"]
        try:
            resp = await asyncio.wait_for(
                self._send(self.client.get_market, ticker, max_retries=0), timeout=self.DIRECT_CHECK_SECONDS
            )
        except asyncio.TimeoutError:
            resp = None
        now = utc_now()
        # The next round can start while this request is in flight. Then this answer no longer matters.
        if self._direct_market is direct and choose_active_market([direct], now) is not None:
            opened = parse_utc(direct["open_time"]) or round_start(now)
            verdict, market = read_round(resp, ticker, opened, now)
            if verdict == ACTIVE and market is not None:
                self._direct_market = self._with_known(market)
                self._store_live_market(self._direct_market)
            elif verdict == WAITING:
                # Not opened yet is older news than the direct confirmation, so it changes nothing.
                status = answered_market(resp)["status"]
                if status != "initialized":
                    self._suppress(ticker, status, opened + ROUND)
                    self.rollover.requeue(ticker, opened)
            elif verdict == REJECTED:
                self._suppress(ticker, None, withheld_until(resp, ticker, opened))
                self.rollover.reject(ticker)
        return self._usable_round(self._direct_market, now) or self._usable_round(listed, now)

    def _usable_round(self, market: dict[str, Any] | None, now: datetime) -> dict[str, Any] | None:
        if market is None or self._is_suppressed(market.get("ticker")) or choose_active_market([market], now) is None:
            return None
        return self._with_known(market)

    async def refresh_series_metadata(self) -> None:
        if self.rollover.held() > 0:
            return
        resp = await self._send(self.client.get_series)
        safe_resp = _sanitize_nonfinite_json(resp)
        raw_ok = resp.get("ok") if isinstance(resp, dict) else None
        raw_status = resp.get("http_status") if isinstance(resp, dict) else None
        envelope_valid = (
            isinstance(resp, dict)
            and "http_status" in resp
            and type(raw_ok) is bool
            and (raw_status is None or type(raw_status) is int)
            and not (raw_ok is True and raw_status != 200)
        )
        # Preserve error envelopes too. A transient failure has no fee transition,
        # even when its response body is a list or another non-series payload.
        if isinstance(safe_resp, dict):
            recv_utc = resp.get("received_at_utc")
            self.raw_writer.append(
                stream="series_metadata",
                ticker=None,
                payload={"request": {k: v for k, v in safe_resp.items() if k != "data"}, "data": safe_resp.get("data")},
                received_at_utc=recv_utc if isinstance(recv_utc, str) else utc_iso(),
            )
        if not envelope_valid:
            self.series_metadata = None
            if self.coordinator is not None and hasattr(self.coordinator, "clear_fee_multiplier_confirmation"):
                self.coordinator.clear_fee_multiplier_confirmation()
            self.store.record_health_event(
                session_id=self.session_id,
                severity="warning",
                event_type="series_metadata_fetch_failed",
                source="kalshi_series",
                message="Malformed or contradictory series metadata response envelope; clearing fee confirmation for new entries",
                details=safe_resp if isinstance(safe_resp, dict) else {"raw": safe_resp},
            )
            return
        if raw_ok is True:
            data_obj = resp.get("data")
            series_obj = data_obj.get("series") if isinstance(data_obj, dict) else None
            explicit_mult = (
                isinstance(data_obj, dict)
                and isinstance(series_obj, dict)
                and str(series_obj.get("ticker") or "").strip() == ALLOWED_SERIES
                and has_explicit_series_fee_multiplier(data_obj)
            )
            if explicit_mult and isinstance(data_obj, dict):
                self.series_metadata = data_obj
                self.fee_multiplier = parse_series_fee_multiplier(data_obj)
                if self.coordinator is not None and hasattr(self.coordinator, "set_fee_multiplier"):
                    self.coordinator.set_fee_multiplier(self.fee_multiplier)
                self._last_series_refresh = time.monotonic()
            else:
                self.series_metadata = None
                if self.coordinator is not None and hasattr(self.coordinator, "clear_fee_multiplier_confirmation"):
                    self.coordinator.clear_fee_multiplier_confirmation()
            if not (explicit_mult and isinstance(data_obj, dict)):
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="series_fee_multiplier_missing",
                    source="kalshi_series",
                    message="Series metadata response omitted explicit positive fee_multiplier; clearing fee confirmation for new entries",
                    details=safe_resp,
                )
        else:
            if raw_status == 200:
                self.series_metadata = None
                if self.coordinator is not None and hasattr(self.coordinator, "clear_fee_multiplier_confirmation"):
                    self.coordinator.clear_fee_multiplier_confirmation()
            self.store.record_health_event(
                session_id=self.session_id,
                severity="warning",
                event_type="series_metadata_fetch_failed",
                source="kalshi_series",
                message=str(resp.get("error", "Unknown error fetching KXBTC15M series metadata")),
                details=safe_resp,
            )

    @staticmethod
    def _is_terminal_settled_market(market_row_or_payload: dict[str, Any]) -> bool:
        """Require terminal settlement status (`finalized` or `settled`), never provisional `determined`."""
        return is_terminal_settled_market_row(market_row_or_payload)

    def _settle_open_episodes_for_market(self, ticker: str, result: str, settled_at_utc: str) -> None:
        outcome_yes = str(result or "").strip().lower() == "yes"
        active_exp_id = getattr(getattr(self.coordinator, "policy", None), "experiment_id", None)
        if self.coordinator is not None:
            if hasattr(self.coordinator, "settle_market"):
                self.coordinator.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)
            else:
                self.coordinator.broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)

        # Also drain any open paper episodes belonging to prior/cutover experiments (or unloaded active rows)
        if hasattr(self.store, "get_all_open_paper_episodes"):
            remaining_exps = {
                str(ep["experiment_id"])
                for ep in self.store.get_all_open_paper_episodes()
                if ep.get("ticker") == ticker and ep.get("experiment_id")
            }
            for other_exp in sorted(remaining_exps):
                if other_exp == active_exp_id and self.coordinator is not None:
                    if hasattr(self.coordinator, "reload_and_settle_market"):
                        self.coordinator.reload_and_settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)
                    else:
                        self.coordinator.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)
                    continue
                legacy_broker = PaperBroker(
                    experiment_id=other_exp,
                    balance_precision=self.config.balance_precision,
                    fee_multiplier=Decimal(self.fee_multiplier),
                    target_roi=None,
                    store=self.store,
                    persist_to_store=True,
                )
                legacy_broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)

    async def _drain_overdue_open_paper_episodes(self) -> None:
        """Resolve any open paper positions across all experiments whose market reached terminal settlement."""
        if not hasattr(self.store, "get_all_open_paper_episodes"):
            return
        open_eps = self.store.get_all_open_paper_episodes()
        if not open_eps:
            return
        now_dt = utc_now()
        seen_tickers: set[str] = set()
        for ep in open_eps:
            tkr = str(ep.get("ticker") or "")
            if not tkr or tkr in seen_tickers or tkr == self.active_ticker:
                continue
            seen_tickers.add(tkr)
            local_mkt = self.store.get_market(tkr)
            if local_mkt and self._is_terminal_settled_market(local_mkt):
                self._settle_open_episodes_for_market(
                    tkr,
                    str(local_mkt["result"]),
                    str(local_mkt.get("settlement_ts") or local_mkt.get("close_time") or utc_iso()),
                )
                continue
            close_dt = parse_utc(local_mkt.get("close_time")) if local_mkt else None
            if close_dt is not None and close_dt > now_dt:
                continue
            if not hasattr(self.client, "get_market"):
                continue
            resp = await self._send(self.client.get_market, tkr)
            if not (resp.get("ok") and isinstance(resp.get("data"), dict)) and hasattr(self.client, "get_historical_market"):
                resp = await self._send(self.client.get_historical_market, tkr)
            if resp.get("ok") and isinstance(resp.get("data"), dict):
                raw_m = resp["data"].get("market")
                if isinstance(raw_m, dict) and str(raw_m.get("ticker", "")) == tkr:
                    self.store.upsert_markets(
                        [market_payload_to_row(raw_m, source_kind="live_collector", fee_multiplier=self.fee_multiplier)]
                    )
                    if self._is_terminal_settled_market(raw_m):
                        self._settle_open_episodes_for_market(
                            tkr,
                            str(raw_m["result"]),
                            str(raw_m.get("settlement_ts") or raw_m.get("close_time") or utc_iso()),
                        )

    async def refresh_settled_markets(self, *, limit: int = 25) -> int:
        if self.rollover.held() > 0:
            # Results already on record can still settle. Ask Kalshi again once the rate limit ends.
            self._rotation_unserved = True
            await self._drain_overdue_open_paper_episodes()
            return 0
        resp = await self._send(self.client.get_markets, status="settled", limit=limit)
        if not (resp["ok"] and isinstance(resp.get("data"), dict)):
            if self.rollover.held() > 0:
                self._rotation_unserved = True
            self.store.record_health_event(
                session_id=self.session_id,
                severity="warning",
                event_type="settled_markets_fetch_failed",
                source="kalshi_settled_markets",
                message=str(resp.get("error", "Unknown error fetching settled markets")),
            )
            await self._drain_overdue_open_paper_episodes()
            return 0
        markets = resp["data"].get("markets", [])
        rows = [
            market_payload_to_row(m, source_kind="live_collector", fee_multiplier=self.fee_multiplier)
            for m in markets
            if str(m.get("ticker", "")).startswith(ALLOWED_SERIES + "-")
        ]
        updated = self.store.upsert_markets(rows)
        for m in markets:
            tkr = m.get("ticker")
            if tkr and self._is_terminal_settled_market(m):
                self._settle_open_episodes_for_market(
                    str(tkr),
                    str(m["result"]),
                    str(m.get("settlement_ts") or m.get("close_time") or utc_iso()),
                )
        await self._drain_overdue_open_paper_episodes()
        self._last_settled_refresh = time.monotonic()
        return updated

    async def poll_once(self) -> dict[str, Any]:
        """Execute one complete public REST poll cycle (markets -> orderbook -> trades)."""
        poll_start = time.monotonic()
        poll_started_utc = utc_iso()
        self.last_poll_started_utc = poll_started_utc
        self.polls_completed += 1
        seq = self.polls_completed
        captures_before = self._captures_done

        if self.coordinator is not None and hasattr(self.coordinator, "expire_stale_orders"):
            self.coordinator.expire_stale_orders(poll_started_utc)

        if (
            seq == 1
            and self._makes_old_reports()
            and self.coordinator is not None
            and hasattr(self.coordinator, "refresh_walk_forward_calibration")
        ):
            if self.running:
                self._schedule_maintenance(calibrate_only=True)
            else:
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
        strike_known = self.active_market is not None and self.active_market.get("floor_strike") not in (None, "")
        need_market_refresh = (
            self.active_market is None
            or active_remaining <= 30.0
            or (time.monotonic() - self._last_open_markets_mono)
            >= (self.LIST_REFRESH_SECONDS if strike_known else self.STRIKE_REFRESH_SECONDS)
        )

        selected_market: dict[str, Any] | None = None
        fresh_list: list[dict[str, Any]] | None = None
        markets_resp_ok = True
        if need_market_refresh and self.rollover.held() > 0:
            # Nothing can be asked right now. Keep the round only while it is open and not paused.
            markets_resp_ok = False
            selected_market = self._current_market(now_dt)
        elif need_market_refresh:
            markets_resp = await self._send(self.client.get_markets, status="open", limit=100)
            markets_resp_ok = bool(markets_resp["ok"])
            if markets_resp_ok and isinstance(markets_resp.get("data"), dict):
                fresh_list = [m for m in markets_resp["data"].get("markets") or [] if isinstance(m, dict)]
                self._cached_open_markets = fresh_list
                self._last_open_markets_mono = time.monotonic()
                # A slow reply can cross the boundary. Judge it by the time it arrived.
                selected_market = self._choose_listed(utc_now())
            else:
                if markets_resp.get("http_status") == 429:
                    selected_market = self._current_market(utc_now())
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
            selected_market = self._choose_listed(now_dt)

        selected_market = await self._keep_confirmed_round(
            selected_market, refreshed=need_market_refresh and markets_resp_ok
        )
        # Save the list only after the direct answer, so a late list cannot overwrite it.
        if fresh_list:
            self._store_open_list(fresh_list, selected_market)
        if selected_market:
            self._select_round(selected_market)
        else:
            self.active_market = None
            self._clear_book_view()
            if markets_resp_ok:
                self.store.record_health_event(
                    session_id=self.session_id,
                    severity="warning",
                    event_type="no_active_market",
                    source="collector",
                    message="No active KXBTC15M window with open_time <= now_utc < close_time",
                )

        obs_summary, new_trades_inserted = await self._capture_round(selected_market, seq, since=captures_before)

        now_m = time.monotonic()
        for previous in [t for t, due in self._retired.items() if due <= now_m]:
            if previous not in self._compressed_tickers and previous != self.active_ticker:
                await asyncio.to_thread(self.raw_writer.compress_market_raw_files, previous)
                self._compressed_tickers.add(previous)
            self._retired.pop(previous, None)

        rotated, self._rotation_unserved = self._rotation_unserved, False
        if rotated or seq == 1 or (time.monotonic() - self._last_settled_refresh >= self.config.settled_refresh_seconds):
            await self.refresh_settled_markets(limit=25)

        if (
            self._last_parquet_refresh == 0.0 and self.valid_books_session >= 1
        ) or (time.monotonic() - self._last_parquet_refresh >= self.config.parquet_refresh_seconds):
            if self.running:
                scheduled = self._schedule_maintenance(calibrate_only=False)
                if scheduled:
                    self._last_parquet_refresh = time.monotonic()
            else:
                self._last_parquet_refresh = time.monotonic()
                await self._run_maintenance_async(calibrate_only=False)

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

    def _choose_listed(self, now: datetime) -> dict[str, Any] | None:
        return choose_active_market(
            [m for m in self._cached_open_markets if not self._is_suppressed(m.get("ticker"))], now
        )

    async def _capture_round(
        self, market: dict[str, Any] | None, seq: int, *, since: int | None = None
    ) -> tuple[dict[str, Any] | None, int]:
        """Capture a round once at a time. The normal poll and an early switch share one request.

        With `since`, reuse a capture of the same round that finished after that count.
        """
        if not market:
            return None, 0
        key = (market["ticker"], self._pauses)
        running = self._captures.get(key)
        if running is not None:
            summary, _ = await asyncio.shield(running)
            return summary, 0
        last = self._last_capture
        if since is not None and last is not None and last[0] == key and last[1] > since:
            return last[2], 0
        if self.rollover.held() > 0:
            return None, 0
        task = asyncio.create_task(self._record_round(market, seq, key))
        self._captures[key] = task
        task.add_done_callback(lambda _: self._captures.pop(key, None))
        return await asyncio.shield(task)

    async def _record_round(
        self, selected_market: dict[str, Any], seq: int, key: tuple[str, int]
    ) -> tuple[dict[str, Any] | None, int]:
        """Record one new REST book and any new trades. Return the book summary and the trade count."""
        new_trades_inserted = 0
        obs_summary: dict[str, Any] | None = None

        if selected_market:
            ticker = selected_market["ticker"]
            book_resp, trades_resp = await asyncio.gather(
                self._send(self.client.get_orderbook, ticker, depth=self.config.orderbook_depth),
                self._send(self.client.get_trades, ticker, limit=100),
            )
            assembled_dt = utc_now()
            assembled_utc = utc_iso(assembled_dt)
            close_dt = parse_utc(selected_market.get("close_time"))
            seconds_to_close = (close_dt - assembled_dt).total_seconds() if close_dt else None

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
                        tid = t["trade_id"]
                        if tid not in self._seen_trade_ids:
                            self._seen_trade_ids.add(tid)
                            self._seen_trade_fifo.append(tid)
                    while len(self._seen_trade_fifo) > 10000:
                        evicted = self._seen_trade_fifo.popleft()
                        self._seen_trade_ids.discard(evicted)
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
                self._captures_done += 1
                self._last_capture = (key, self._captures_done, book_sum)
                # A reply can land after the switch, after the close or after a pause. Keep the
                # record, but never show or score it as the current book.
                current = self._current_market(assembled_dt) if key == (self.active_ticker, self._pauses) else None
                still_current = current is not None
                if still_current:
                    self.latest_book_summary = book_sum
                    self.latest_friction_yes = friction_yes
                    self.latest_friction_no = friction_no
                if book_sum["usable"]:
                    self.valid_books_session += 1
                    if still_current and self._is_newest(book_resp["received_at_utc"]):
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
                if self.coordinator is not None and still_current:
                    eval_now_utc = assembled_utc
                    ws_driving_live = bool(
                        self.ws_adapter is not None
                        and getattr(self.ws_adapter, "coordinator", None) is not None
                        and hasattr(self.ws_adapter, "is_live_book_fresh")
                        and self.ws_adapter.is_live_book_fresh(ticker, eval_now_utc, max_age_seconds=2.5)
                    )
                    if not ws_driving_live:
                        live_brti = (
                            getattr(self.ws_adapter, "latest_brti", None)
                            if self.ws_adapter is not None
                            else None
                        )
                        live_ring = (
                            getattr(self.ws_adapter, "brti_ring", None)
                            if self.ws_adapter is not None
                            else None
                        )
                        # Preserve true book receipt timestamp on book_state while evaluating at assembled_utc (post-gather)
                        self.coordinator.evaluate_live_tick(
                            market_meta=current,
                            book=book_state,
                            decision_utc=eval_now_utc,
                            poll_latency_ms=book_resp.get("latency_ms"),
                            settlement_context=live_brti,
                            brti_ring=live_ring,
                            is_book_event=True,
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

        return obs_summary, new_trades_inserted

    def _is_newest(self, received_at_utc: str) -> bool:
        received, last = parse_utc(received_at_utc), parse_utc(self.last_valid_book_utc)
        return received is None or last is None or received >= last

    def _makes_old_reports(self) -> bool:
        """The replay and walk-forward reports load whole markets, which stops every thread, live prices included.

        The fair-value strategy uses neither of them, so its recorder leaves both to the run-replay and
        walk-forward-study commands.
        """
        policy = getattr(self.coordinator, "policy", None)
        return not getattr(policy, "require_brti_fair_value", False)

    def _name_waiting_archives(self) -> None:
        """If an export could not give an archive its final name, try once more. The replay report does that too."""
        errors = []
        for waiting in sorted((self.config.parquet_dir / "trades_by_market").glob("*.parquet.gen_committed.*")):
            archive = waiting.parent / waiting.name.split(".gen_committed.")[0]
            try:
                record = verify_or_promote_parquet_partition(self.store, f"trades_by_market/{archive.name}", archive)
                if record and not archive.exists():
                    raise RuntimeError(f"Archive {archive.name} is missing, and its waiting copy does not match its record")
            except Exception as error:  # The others still get their try.
                errors.append(error)
        if errors:
            raise errors[0]

    def _schedule_maintenance(self, *, calibrate_only: bool) -> bool:
        if self._shutting_down:
            return False
        if self._maintenance_task is not None and not self._maintenance_task.done():
            if not calibrate_only:
                self._pending_full_maintenance = True
            return False
        self._maintenance_task = asyncio.create_task(self._run_maintenance_async(calibrate_only=calibrate_only))
        return True

    async def _run_maintenance_async(self, *, calibrate_only: bool = False) -> None:
        run_full = not calibrate_only
        while True:
            try:
                if self._shutting_down:
                    return
                if run_full:
                    closed_before = utc_iso(utc_now() - timedelta(seconds=120))
                    pending_closed = [
                        t
                        for t in self.store.get_closed_observed_tickers(closed_before)
                        if t != self.active_ticker and t not in self._compressed_tickers
                    ]
                    if pending_closed and not self._shutting_down:
                        if hasattr(self.raw_writer, "compress_closed_market_raw_files"):
                            await asyncio.to_thread(
                                self.raw_writer.compress_closed_market_raw_files,
                                pending_closed,
                                exclude_ticker=self.active_ticker,
                            )
                        else:
                            for closed_ticker in pending_closed:
                                if self._shutting_down:
                                    return
                                await asyncio.to_thread(self.raw_writer.compress_market_raw_files, closed_ticker)
                        self._compressed_tickers.update(pending_closed)
                    if self._shutting_down:
                        return
                    await asyncio.to_thread(self.raw_writer.compress_prior_global_files, utc_iso()[:10])
                    if self._shutting_down:
                        return
                    await asyncio.to_thread(self.parquet_analytics.export_all, self.store)
                    if self._shutting_down:
                        return
                    if self._makes_old_reports():
                        await asyncio.to_thread(
                            run_recorded_l2_replay,
                            store=self.store,
                            raw_dir=self.config.raw_dir,
                            cache_dir=self.config.parquet_dir,
                            balance_precision=self.config.balance_precision,
                        )
                    else:
                        await asyncio.to_thread(self._name_waiting_archives)
                if (
                    not self._shutting_down
                    and self._makes_old_reports()
                    and self.coordinator is not None
                    and hasattr(self.coordinator, "refresh_walk_forward_calibration")
                ):
                    await asyncio.to_thread(
                        self.coordinator.refresh_walk_forward_calibration,
                        raw_dir=self.config.raw_dir,
                        cache_dir=self.config.parquet_dir,
                    )
            except Exception as exc:  # pragma: no cover - defensive background guard
                logger.exception("Background maintenance task failed")
                if not self._shutting_down:
                    self.store.record_health_event(
                        session_id=self.session_id,
                        severity="warning",
                        event_type="background_maintenance_error",
                        source="collector_maintenance",
                        message=f"{type(exc).__name__}: {exc}",
                    )
            if self._pending_full_maintenance and not self._shutting_down:
                self._pending_full_maintenance = False
                self._last_parquet_refresh = time.monotonic()
                run_full = True
                continue
            break

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Run continuous collection until stop_event is set, draining in-flight background threads before exit."""
        self.running = True
        self._shutting_down = False
        rollover_task = asyncio.create_task(self.rollover.run())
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
                # A rate limit holds back requests, not this loop, which also expires resting orders.
                backoff = (
                    min(30.0, self.config.poll_interval_seconds * (2 ** min(self.consecutive_errors, 4)))
                    if self.consecutive_errors > 0 and self.rollover.held() <= 0
                    else self.config.poll_interval_seconds
                )
                sleep_seconds = max(0.1, backoff - (time.monotonic() - loop_start))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.running = False
            self._shutting_down = True
            self._pending_full_maintenance = False
            rollover_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await rollover_task
            captures = list(self._captures.values())
            for capture in captures:
                capture.cancel()
            await asyncio.gather(*captures, return_exceptions=True)
            # Wait cleanly for any currently executing asyncio.to_thread maintenance step to finish before SQLite closes
            if self._maintenance_task is not None and not self._maintenance_task.done():
                try:
                    await asyncio.shield(self._maintenance_task)
                except Exception:
                    pass
            if self._owns_client:
                await self.client.aclose()
