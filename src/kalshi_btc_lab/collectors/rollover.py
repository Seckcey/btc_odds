"""Switch rounds on time, even while Kalshi's open-market list still shows the old one.

A scheduled opening sends no notice, so the clock drives this. The next ticker comes from
the unopened list and stays a private candidate until a direct lookup says that exact market
is active. Without a candidate, a list filtered to this round's closing time must show one
exact active market. No ticker is ever guessed, and nothing here stores a price.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import re
import time
from typing import Any

from ..config import ALLOWED_SERIES
from ..economics import to_decimal, validate_price
from ..time_utils import parse_utc, utc_now
from .kalshi_http import retry_after_seconds

logger = logging.getLogger(__name__)

ROUND = timedelta(minutes=15)
ROUND_TICKER = re.compile(rf"{ALLOWED_SERIES}-[A-Z0-9]+-[0-9]{{2}}")

ACTIVE, WAITING, REJECTED, UNKNOWN = "active", "waiting", "rejected", "unknown"


def round_start(now: datetime) -> datetime:
    return now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)


def _time(value: Any) -> datetime | None:
    return parse_utc(value) if isinstance(value, str) else None


def is_round(market: Any, opened: datetime) -> bool:
    """Require this series, a full round ticker and the exact 15-minute window."""
    if not isinstance(market, dict):
        return False
    ticker, event = market.get("ticker"), market.get("event_ticker")
    return (
        isinstance(ticker, str)
        and ROUND_TICKER.fullmatch(ticker) is not None
        and market.get("series_ticker") in (None, "", ALLOWED_SERIES)
        and (event in (None, "") or str(event).startswith(ALLOWED_SERIES + "-"))
        and round_start(opened) == opened
        and _time(market.get("open_time")) == opened
        and _time(market.get("close_time")) == opened + ROUND
    )


def usable_price_ranges(ranges: Any) -> bool:
    """The readers cannot start without a price grid, so require a small, well-formed one."""
    if not isinstance(ranges, (list, tuple)) or not 1 <= len(ranges) <= 20:
        return False
    try:
        for band in ranges:
            low, high, step = validate_price(band["start"]), validate_price(band["end"]), to_decimal(band["step"])
            if not low < high or not Decimal("0.0001") <= step <= high - low:
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return True


def find_upcoming(data: Any, opened: datetime) -> str | None:
    """Return the one initialized market for this window. Any conflicting claim means none."""
    markets = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(markets, list):
        return None
    claims = [m for m in markets if isinstance(m, dict) and _time(m.get("open_time")) == opened]
    if not claims or not all(is_round(m, opened) and m.get("status") == "initialized" for m in claims):
        return None
    tickers = {m["ticker"] for m in claims}
    return tickers.pop() if len(tickers) == 1 else None


def find_open_round(data: Any, opened: datetime, now: datetime) -> dict[str, Any] | None:
    """Return the one active market in a reply filtered to this window. Anything else in it means none."""
    markets = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(markets, list) or len(markets) != 1 or not opened <= now < opened + ROUND:
        return None
    [market] = markets
    if is_round(market, opened) and market.get("status") == "active" and usable_price_ranges(market.get("price_ranges")):
        return market
    return None


def find_paused(data: Any, opened: datetime) -> tuple[str, str] | None:
    """Return the ticker and status if a reply filtered to this window says its one exact round is not trading."""
    markets = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(markets, list) or len(markets) != 1 or not is_round(markets[0], opened):
        return None
    ticker, status = markets[0]["ticker"], markets[0].get("status")
    return (ticker, status) if isinstance(status, str) and status not in ("", "active", "initialized") else None


def answered_market(resp: Any) -> dict[str, Any]:
    """The market in a successful direct reply, or an empty one."""
    data = resp.get("data") if isinstance(resp, dict) and resp.get("ok") is True else None
    market = data.get("market") if isinstance(data, dict) else None
    return market if isinstance(market, dict) else {}


def withheld_until(resp: Any, ticker: str, opened: datetime) -> datetime:
    """A round taken out of use stays out until its expected or corrected close, whichever is later."""
    market, expected = answered_market(resp), opened + ROUND
    corrected = _time(market.get("close_time")) if market.get("ticker") == ticker else None
    return max(expected, corrected) if corrected is not None else expected


def read_round(resp: Any, ticker: str, opened: datetime, now: datetime) -> tuple[str, dict[str, Any] | None]:
    """Judge a direct lookup. A failed, malformed or incomplete reply proves nothing about the market."""
    market = answered_market(resp)
    if not market:
        return UNKNOWN, None
    if market.get("ticker") != ticker or not is_round(market, opened):
        return REJECTED, None
    status = market.get("status")
    if not isinstance(status, str) or not status:
        return UNKNOWN, None
    if status != "active" or not opened <= now < opened + ROUND:
        return WAITING, None
    return (ACTIVE, market) if usable_price_ranges(market.get("price_ranges")) else (UNKNOWN, None)


def retry_seconds(elapsed: float) -> float:
    """Ask often only in the first seconds without a round, then back off."""
    return 0.5 if elapsed < 5 else 1.0 if elapsed < 20 else 3.0 if elapsed < 120 else 15.0


class RoundRollover:
    """One small task beside the normal poll, so a slow request there cannot delay a switch."""

    PREPARE_SECONDS = 180.0
    PREPARE_RETRY_SECONDS = 20.0
    REQUEST_SECONDS = 2.0
    REQUEST_GAP_SECONDS = 0.4
    IDLE_SECONDS = 2.0
    MAX_THROTTLE_SECONDS = 60.0

    def __init__(
        self,
        client: Callable[[], Any],
        *,
        current: Callable[[datetime], dict[str, Any] | None],
        activate: Callable[[dict[str, Any]], Awaitable[None]],
        withhold: Callable[[str, str | None, datetime], None] | None = None,
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._client = client
        self._current = current
        self._activate = activate
        # Told the ticker, the reported status and how long to leave the round out.
        # No status means that its details contradicted the round.
        self._withhold = withhold or (lambda ticker, status, until: None)
        self._now = now or (lambda: utc_now())
        self._monotonic = monotonic or (lambda: time.monotonic())
        # Opening time to ticker, for the running round and the next one only.
        self.candidates: dict[datetime, str] = {}
        # Tickers whose own details contradicted this round. Nothing revives them before the next one.
        self.rejected: set[str] = set()
        self._round: datetime | None = None
        self._missing_since: float | None = None
        self._throttled_until = self._gap_until = float("-inf")
        self._next_prepare = self._next_confirm = float("-inf")

    def held(self) -> float:
        """Seconds until Kalshi's last rate limit allows another request."""
        return max(0.0, self._throttled_until - self._monotonic())

    def note(self, resp: Any) -> None:
        """Share a rate limit seen by any of the collector's requests."""
        if isinstance(resp, dict) and resp.get("http_status") == 429:
            wait = min(self.MAX_THROTTLE_SECONDS, max(1.0, retry_after_seconds(resp)))
            self._throttled_until = max(self._throttled_until, self._monotonic() + wait)

    def requeue(self, ticker: str, opened: datetime) -> None:
        """Keep asking about a running round that was just reported as paused, starting from a short wait."""
        if ticker not in self.rejected and opened == round_start(self._now()):
            self.candidates[opened] = ticker
            self._missing_since = self._monotonic()
            self._next_confirm = self._missing_since + retry_seconds(0)

    def reject(self, ticker: str) -> None:
        self.rejected.add(ticker)
        self.candidates = {at: known for at, known in self.candidates.items() if known != ticker}

    async def _ask(self, call: Any, *args: Any, timeout: float, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = await asyncio.wait_for(call(*args, max_retries=0, **kwargs), timeout=timeout)
        except asyncio.TimeoutError:
            resp = {}
        finally:
            self._gap_until = self._monotonic() + self.REQUEST_GAP_SECONDS
        self.note(resp)
        return resp if isinstance(resp, dict) else {}

    async def step(self) -> float:
        """Send at most one request and return the longest wait before the next step."""
        now = self._now()
        opened = round_start(now)
        following = opened + ROUND
        if opened != self._round:
            self._round = opened
            self.rejected.clear()
            self._missing_since = None
            self._next_prepare = self._next_confirm = float("-inf")
        self.candidates = {at: ticker for at, ticker in self.candidates.items() if at >= opened}
        left = (following - now).total_seconds()
        market = self._current(now)
        if market is not None:
            self._missing_since = None
            self._next_confirm = float("-inf")
        hold = max(self.held(), self._gap_until - self._monotonic())
        if hold > 0:
            return min(hold, left)
        wait = self.IDLE_SECONDS
        if market is None:
            due = self._next_confirm - self._monotonic()
            if due <= 0:
                # Come back before a long retry is due, so the next round can still be prepared.
                wait = min(self.IDLE_SECONDS, await self._confirm(opened))
                return min(wait, max(0.0, (following - self._now()).total_seconds()))
            wait = min(wait, due)
        wait = min(wait, await self._prepare(following, left, market))
        # Read the clock again. A request may have used up most of the time left.
        return min(wait, max(0.0, (following - self._now()).total_seconds()))

    async def _prepare(self, following: datetime, left: float, market: dict[str, Any] | None) -> float:
        if left > self.PREPARE_SECONDS:
            return left - self.PREPARE_SECONDS
        # A gap or overlap after the current round is not a normal handover. Leave it to the open list.
        if (
            following in self.candidates
            or left < 1.0
            or (market is not None and _time(market.get("close_time")) != following)
        ):
            return self.IDLE_SECONDS
        wait = self._next_prepare - self._monotonic()
        if wait > 0:
            return wait
        self._next_prepare = self._monotonic() + self.PREPARE_RETRY_SECONDS
        resp = await self._ask(
            self._client().get_markets, status="unopened", limit=100, timeout=min(self.REQUEST_SECONDS, left)
        )
        ticker = find_upcoming(resp.get("data"), following) if resp.get("ok") is True else None
        if ticker is not None:
            self.candidates[following] = ticker
        return self.IDLE_SECONDS

    async def _confirm(self, opened: datetime) -> float:
        if self._missing_since is None:
            self._missing_since = self._monotonic()
        pause = retry_seconds(self._monotonic() - self._missing_since)
        ticker = self.candidates.get(opened)
        try:
            if ticker is not None:
                resp = await self._ask(self._client().get_market, ticker, timeout=self.REQUEST_SECONDS)
            else:
                # A restart or a failed preparation. The round is already open, so ask for its exact window.
                resp = await self._ask(
                    self._client().get_markets_closing, opened + ROUND, timeout=self.REQUEST_SECONDS
                )
        finally:
            self._next_confirm = self._monotonic() + pause
        now = self._now()
        current = self._current(now)
        if current is not None and current.get("ticker") != ticker:
            return 0.0  # The normal poll found the round first.
        if ticker is not None:
            verdict, market = read_round(resp, ticker, opened, now)
            if verdict == REJECTED:
                self.reject(ticker)
                self._withhold(ticker, None, withheld_until(resp, ticker, opened))
            elif verdict == WAITING and now < opened + ROUND:
                # Not opened yet is older news than any active status already on record.
                status = answered_market(resp)["status"]
                if status not in ("initialized", "active"):
                    self._withhold(ticker, status, opened + ROUND)
            elif current is None and resp.get("http_status") == 404:
                self.candidates.pop(opened, None)
            if current is not None:
                return 0.0
        else:
            data = resp.get("data") if resp.get("ok") is True else None
            market = find_open_round(data, opened, now)
            if market is not None and market["ticker"] in self.rejected:
                market = None
            paused = find_paused(data, opened)
            if paused is not None and now < opened + ROUND:
                self._withhold(*paused, opened + ROUND)
        if market is None:
            return pause
        await self._activate(market)
        self.candidates.pop(opened, None)
        return 0.0

    async def run(self) -> None:
        """Run until cancelled."""
        while True:
            try:
                delay = await self.step()
            except Exception as exc:
                logger.warning("Round switch check failed (%s). The normal poll continues.", type(exc).__name__)
                delay = self.IDLE_SECONDS
            await asyncio.sleep(max(0.05, delay))
