"""Strict GET-only, KXBTC15M-only Kalshi public REST transport with latency and error recording."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
import json
import math
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from ..config import ALLOWED_HTTP_HOSTS, ALLOWED_SERIES
from ..time_utils import utc_iso

MAX_RESPONSE_BYTES = 8_000_000
VALID_TICKER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")


def is_valid_kxbtc15m_ticker(ticker: str) -> bool:
    return (
        bool(ticker)
        and ticker.startswith(ALLOWED_SERIES + "-")
        and all(ch in VALID_TICKER_CHARS for ch in ticker)
    )


def _valid_close_window(query: dict[str, list[str]]) -> bool:
    """A close-time filter must name one round's end, within a second either side."""
    low, high = query.get("min_close_ts"), query.get("max_close_ts")
    if low is None and high is None:
        return True
    if low is None or high is None or len(low) != 1 or len(high) != 1:
        return False
    if not all(v.isascii() and v.isdigit() and len(v) <= 10 for v in (low[0], high[0])):
        return False
    return 0 <= int(high[0]) - int(low[0]) <= 2


def retry_after_seconds(resp: Any, default: float = 2.0) -> float:
    """Read a rate-limit reply's Retry-After, whatever its letter case. Unusable values give the default."""
    headers = resp.get("http_headers") if isinstance(resp, dict) else None
    for name, value in (headers.items() if isinstance(headers, dict) else ()):
        if str(name).lower() == "retry-after":
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                return default
            return seconds if math.isfinite(seconds) and seconds >= 0 else default
    return default


def allowed_kalshi_url(url: str) -> bool:
    """Allowlist strictly read-only Kalshi KXBTC15M public market-data GET URLs."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in ALLOWED_HTTP_HOSTS or parsed.fragment:
        return False

    path = parsed.path
    query = parse_qs(parsed.query, keep_blank_values=True)

    if path == f"/trade-api/v2/series/{ALLOWED_SERIES}":
        return True
    if path == "/trade-api/v2/series/fee_changes":
        return query.get("series_ticker") == [ALLOWED_SERIES]
    if path == "/trade-api/v2/markets":
        status_vals = query.get("status")
        valid_status = status_vals is None or (len(status_vals) == 1 and status_vals[0] in {"open", "settled", "closed", "unopened"})
        return query.get("series_ticker") == [ALLOWED_SERIES] and valid_status and _valid_close_window(query)
    if path == "/trade-api/v2/markets/trades":
        tickers = query.get("ticker", [])
        return len(tickers) == 1 and is_valid_kxbtc15m_ticker(tickers[0])
    if path == "/trade-api/v2/markets/candlesticks":
        raw_tickers = query.get("market_tickers", [])
        if len(raw_tickers) != 1 or not raw_tickers[0]:
            return False
        return all(is_valid_kxbtc15m_ticker(t) for t in raw_tickers[0].split(","))
    if path.startswith(f"/trade-api/v2/markets/{ALLOWED_SERIES}-") and path.endswith("/orderbook"):
        parts = path.split("/")
        return len(parts) == 6 and is_valid_kxbtc15m_ticker(parts[4])
    if path.startswith(f"/trade-api/v2/markets/{ALLOWED_SERIES}-"):
        parts = path.split("/")
        return len(parts) == 5 and is_valid_kxbtc15m_ticker(parts[4])
    if path == "/trade-api/v2/historical/cutoff":
        return True
    if path == "/trade-api/v2/historical/markets":
        return query.get("series_ticker") == [ALLOWED_SERIES]
    if path.startswith(f"/trade-api/v2/historical/markets/{ALLOWED_SERIES}-"):
        parts = path.split("/")
        return len(parts) == 6 and is_valid_kxbtc15m_ticker(parts[5])

    return False


class KalshiPublicClient:
    """Async GET-only client for public Kalshi KXBTC15M REST endpoints."""

    def __init__(
        self,
        *,
        api_base: str = "https://external-api.kalshi.com/trade-api/v2",
        timeout_seconds: float = 8.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        # A collector sets this to the seconds left on the rate limit all its requests share.
        # This client then never waits out a 429 itself, and never retries during that wait.
        self.held: Callable[[], float] | None = None
        self._client = httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={
                "Accept": "application/json",
                "User-Agent": "KalshiBtcLabReadOnly/0.1",
            },
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def build_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        clean_path = path if path.startswith("/") else "/" + path
        url = f"{self.api_base}{clean_path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        return url

    async def get_json(
        self,
        path: str,
        *,
        source: str,
        params: dict[str, Any] | None = None,
        max_retries: int = 1,
    ) -> dict[str, Any]:
        """Perform a strictly allowlisted GET request and return full receipt/latency metadata."""
        url = self.build_url(path, params)
        requested_at = utc_iso()
        started = time.monotonic()

        base_record: dict[str, Any] = {
            "source": source,
            "url": url,
            "method": "GET",
            "requested_at_utc": requested_at,
            "received_at_utc": None,
            "latency_ms": None,
            "http_status": None,
            "ok": False,
        }
        if not allowed_kalshi_url(url):
            base_record["received_at_utc"] = utc_iso()
            base_record["latency_ms"] = round((time.monotonic() - started) * 1000.0, 3)
            base_record["error"] = {
                "type": "blocked_url",
                "message": f"URL rejected by strict KXBTC15M GET-only allowlist: {url}",
            }
            return base_record

        last_record = dict(base_record)
        for attempt in range(max_retries + 1):
            attempt_start = time.monotonic()
            record = dict(base_record)
            record["requested_at_utc"] = utc_iso()
            try:
                response = await self._client.get(url)
                record["http_status"] = response.status_code
                record["http_headers"] = {
                    k: response.headers[k]
                    for k in ("Date", "Age", "Cache-Control", "Retry-After")
                    if k in response.headers
                }
                if 300 <= response.status_code < 400:
                    record["error"] = {
                        "type": "redirect_blocked",
                        "message": f"HTTP redirect ({response.status_code}) refused",
                    }
                elif response.status_code == 200:
                    raw_bytes = response.content
                    if len(raw_bytes) > MAX_RESPONSE_BYTES:
                        raise ValueError(f"Response exceeded {MAX_RESPONSE_BYTES} bytes")
                    record["data"] = json.loads(raw_bytes.decode("utf-8"))
                    record["ok"] = True
                else:
                    record["error"] = {
                        "type": "http_error",
                        "message": f"HTTP {response.status_code}",
                        "body_excerpt": response.text[:1024],
                    }
            except (httpx.HTTPError, ValueError, json.JSONDecodeError) as exc:
                record["error"] = {
                    "type": type(exc).__name__,
                    "message": str(exc),
                }
            record["received_at_utc"] = utc_iso()
            record["latency_ms"] = round((time.monotonic() - attempt_start) * 1000.0, 3)
            last_record = record
            if record["ok"]:
                return record
            if attempt < max_retries and record.get("http_status") in (429, 500, 502, 503, 504):
                if self.held is not None and record["http_status"] == 429:
                    return record
                retry_after_raw = (record.get("http_headers") or {}).get("Retry-After")
                try:
                    sleep_s = min(5.0, float(retry_after_raw)) if retry_after_raw else min(2.0, 0.5 * (2**attempt))
                except ValueError:
                    sleep_s = 0.5
                await asyncio.sleep(sleep_s)
                # Another request may have been rate limited in the meantime.
                if self.held is not None and self.held() > 0:
                    return record
                continue
            return record
        return last_record

    async def get_series(self) -> dict[str, Any]:
        return await self.get_json(f"/series/{ALLOWED_SERIES}", source="kalshi_series")

    async def get_markets(self, *, status: str = "open", limit: int = 100, max_retries: int = 1) -> dict[str, Any]:
        return await self.get_json(
            "/markets",
            source=f"kalshi_{status}_markets",
            params={"series_ticker": ALLOWED_SERIES, "status": status, "limit": limit},
            max_retries=max_retries,
        )

    async def get_markets_closing(self, closes_at: datetime, *, max_retries: int = 0) -> dict[str, Any]:
        """List this series' markets that close at one exact time, whatever their status."""
        end = int(closes_at.timestamp())
        return await self.get_json(
            "/markets",
            source="kalshi_round_markets",
            params={"series_ticker": ALLOWED_SERIES, "min_close_ts": end - 1, "max_close_ts": end + 1, "limit": 100},
            max_retries=max_retries,
        )

    async def get_market(self, ticker: str, *, max_retries: int = 1) -> dict[str, Any]:
        if not is_valid_kxbtc15m_ticker(ticker):
            raise ValueError(f"Refused non-KXBTC15M ticker for market lookup: {ticker!r}")
        encoded = quote(ticker, safe="")
        return await self.get_json(
            f"/markets/{encoded}",
            source="kalshi_single_market",
            max_retries=max_retries,
        )

    async def get_historical_market(self, ticker: str) -> dict[str, Any]:
        if not is_valid_kxbtc15m_ticker(ticker):
            raise ValueError(f"Refused non-KXBTC15M ticker for historical market lookup: {ticker!r}")
        encoded = quote(ticker, safe="")
        return await self.get_json(
            f"/historical/markets/{encoded}",
            source="kalshi_historical_single_market",
        )

    async def get_orderbook(self, ticker: str, *, depth: int = 0) -> dict[str, Any]:
        if not is_valid_kxbtc15m_ticker(ticker):
            raise ValueError(f"Refused non-KXBTC15M ticker for orderbook: {ticker!r}")
        encoded = quote(ticker, safe="")
        return await self.get_json(
            f"/markets/{encoded}/orderbook",
            source="kalshi_orderbook",
            params={"depth": depth},
        )

    async def get_trades(self, ticker: str, *, limit: int = 100) -> dict[str, Any]:
        if not is_valid_kxbtc15m_ticker(ticker):
            raise ValueError(f"Refused non-KXBTC15M ticker for trades: {ticker!r}")
        return await self.get_json(
            "/markets/trades",
            source="kalshi_public_trades",
            params={"ticker": ticker, "limit": limit},
        )


def has_explicit_series_fee_multiplier(series_payload: dict[str, Any]) -> bool:
    """Return True only when the series response contains an explicit positive numeric fee_multiplier."""
    series = series_payload.get("series") if isinstance(series_payload, dict) else None
    if not isinstance(series, dict):
        return False
    raw = series.get("fee_multiplier")
    if raw in (None, "") or isinstance(raw, bool):
        return False
    try:
        dec = Decimal(str(raw))
        return dec.is_finite() and Decimal("0") < dec <= Decimal("10")
    except Exception:
        return False


def parse_series_fee_multiplier(series_payload: dict[str, Any]) -> str:
    """Extract fee_multiplier as a string, defaulting safely to '1'."""
    if not has_explicit_series_fee_multiplier(series_payload):
        return "1"
    raw = series_payload["series"]["fee_multiplier"]
    return str(Decimal(str(raw)))
