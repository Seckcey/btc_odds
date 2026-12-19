"""Read-only, per-second view of the active Bitcoin market. No exchange requests."""

from datetime import datetime
import math

from .collectors.public_poller import PublicRestCollector, choose_active_market
from .collectors.ws_adapter import KalshiWebSocketAdapter
from .fair_value import MAX_SOURCE_RECEIPT_SKEW_MS
from .time_utils import parse_utc, utc_iso


def _asks(adapter: KalshiWebSocketAdapter, ticker: str, opened: int, now: int) -> dict | None:
    # Take a detached copy so calculating the two offers never changes the live ladder.
    book = adapter.books.get(ticker)
    if book is None or not adapter.is_connected:
        return None
    snapshot = book.immutable_copy()
    received = parse_utc(snapshot.local_received_at_utc)
    if not received or snapshot.ticker != ticker or not snapshot.is_usable or snapshot.crossed_book:
        return None
    received_ms = int(received.timestamp() * 1000)
    as_of = min(received_ms, snapshot.exchange_ts_ms or received_ms)
    if as_of < opened or now - as_of > 3000 or received_ms > now or (snapshot.exchange_ts_ms or 0) > now:
        return None
    yes = snapshot.asks_ascending("yes")
    no = snapshot.asks_ascending("no")
    return {
        "at": as_of,
        "yes": float(yes[0][0] * 100) if yes else None,
        "no": float(no[0][0] * 100) if no else None,
    }


def round_snapshot(
    collector: PublicRestCollector | None,
    adapter: KalshiWebSocketAdapter | None,
    now: datetime,
    since_ms: int | None = None,
) -> dict:
    """Read the same validated ticks used by the collector, including a short overlap for late arrivals."""
    now_ms = int(now.timestamp() * 1000)
    market = collector.active_market if collector else None
    if not market or not choose_active_market([market], now):
        return {"now": now_ms, "market": None}

    opened = int(parse_utc(market["open_time"]).timestamp() * 1000)
    closed = int(parse_utc(market["close_time"]).timestamp() * 1000)
    ticker = market["ticker"]
    strike = market.get("floor_strike")
    if strike is None:
        strike = market.get("cap_strike")
    try:
        target = float(strike)
        strike = target if math.isfinite(target) and target > 0 else None
    except (ValueError, TypeError, OverflowError):
        strike = None

    start = opened
    if since_ms is not None and opened <= since_ms <= now_ms:
        start = max(opened, since_ms - MAX_SOURCE_RECEIPT_SKEW_MS)
    ticks = adapter.brti_ring.causal_ticks_as_of(utc_iso(now)) if adapter else []
    points = [[t.source_ts_ms, t.value] for t in ticks if start <= t.source_ts_ms <= now_ms]
    last = next((t for t in reversed(ticks) if opened <= t.source_ts_ms <= now_ms), None)
    price = None
    if last and adapter and adapter.latest_brti is not None and adapter.is_connected:
        stamp = min(last.source_ts_ms, int(last.received_dt.timestamp() * 1000))
        if now_ms - stamp <= 4000:
            price = {
                "at": stamp,
                "value": last.value,
                "average": last.avg_60s_value if last.avg_60s_window_size == 60 else None,
            }

    return {
        "now": now_ms,
        "market": {"ticker": ticker, "open": opened, "close": closed, "target": strike},
        "points": points,
        "price": price,
        "asks": _asks(adapter, ticker, opened, now_ms) if adapter else None,
    }
