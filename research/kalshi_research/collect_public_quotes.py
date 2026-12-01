#!/usr/bin/env python3
"""Bounded, read-only KXBTC15M public quote recorder (Python 3.10+ stdlib).

Example:
    python collect_public_quotes.py --duration 25 --interval 2 --output results/kalshi_only_sample

Default duration is 30 seconds; an explicit duration may be 1..3600 seconds.
There are no credentials, portfolio calls, order endpoints, or trading logic.
Only public Kalshi KXBTC15M metadata and order books can be requested. Other
hosts, other endpoint families, and HTTP redirects are refused before access.
Each HTTP component records its own request/receipt times and request latency.
The collector discovers the current open ticker on every poll, so it can rotate
across quarter-hour windows. Files are new-only; existing runs are not replaced.

LIMITATIONS: REST snapshots miss every change between polls and do not establish
queue position, executions, or subsecond price lead/lag. Kalshi's metadata
updated_time is NOT a quote timestamp. The current REST book does not provide an
exchange event timestamp, so its true age is unknown even after a fast response.
A production research recorder still needs authenticated Kalshi order-book and
BRTI WebSockets, sequence-gap recovery, and exact settlement-label verification.

Sources checked November 30, 2026 (America/Los_Angeles):
https://docs.kalshi.com/getting_started/quick_start_market_data
https://docs.kalshi.com/api-reference/market/get-market-orderbook
https://docs.kalshi.com/websockets/orderbook-updates
https://docs.kalshi.com/websockets/cfbenchmarks-value
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request


KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"
MARKETS_URL = KALSHI_BASE + "/markets?series_ticker=KXBTC15M&status=open&limit=100"
LIMITATIONS = [
    "REST snapshots omit all intervening quote/order-book changes and queue priority.",
    "Kalshi book exchange-event time is unavailable; quote staleness is unknown.",
    "Kalshi metadata updated_time is not a quote timestamp.",
    "Different HTTP responses are not an atomic cross-source snapshot.",
    "Only Kalshi KXBTC15M public metadata and order books are requested.",
    "No probability, signal, position, fill, or P&L is inferred by this recorder.",
    "Full authenticated order-book and BRTI WebSocket recording remains necessary.",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def decimal_value(value) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def allowed_kalshi_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    prefix = "/trade-api/v2/markets/" + SERIES + "-"
    valid_list = (parsed.path == "/trade-api/v2/markets"
                  and query.get("series_ticker") == [SERIES]
                  and query.get("status") == ["open"])
    ticker = parsed.path.split("/")[-2] if "/" in parsed.path else ""
    valid_book = (
        parsed.path.startswith(prefix) and parsed.path.endswith("/orderbook")
        and parsed.path.count("/") == 5
        and all(char in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-" for char in ticker)
    )
    return (parsed.scheme == "https" and parsed.netloc == "external-api.kalshi.com"
            and (valid_list or valid_book) and not parsed.fragment)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a server redirect, including a redirect to another provider."""
    def redirect_request(self, request, response, code, message, headers, new_url):
        raise urllib.error.HTTPError(request.full_url, code, "HTTP redirects are disabled", headers, response)


def http_get(url: str, source: str, deadline: float, timeout: float) -> dict:
    """GET only. Record failures without recycling an earlier successful value."""
    started = time.monotonic()
    record = {
        "source": source, "url": url, "method": "GET",
        "requested_at_utc": utc_now(), "received_at_utc": None,
        "latency_ms": None, "http_status": None, "ok": False,
    }
    if not allowed_kalshi_url(url):
        record["error"] = {"type": "blocked_source", "message": "Only the allowlisted Kalshi public market endpoints are supported"}
        return record
    remaining = deadline - started
    if remaining < 0.05:
        record["error"] = {"type": "duration_budget_exhausted"}
        return record
    request = urllib.request.Request(
        url, method="GET",
        headers={"Accept": "application/json", "User-Agent": "PersonalKalshiResearchRecorder/1.0"},
    )
    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=min(timeout, remaining)) as response:
            record["http_status"] = response.status
            record["http_headers"] = {
                key: response.headers.get(key) for key in ("Date", "Age", "Cache-Control")
                if response.headers.get(key) is not None
            }
            raw = response.read(4_000_001)
            if len(raw) > 4_000_000:
                raise ValueError("Response exceeded the 4 MB per-request limit")
            record["data"] = json.loads(raw.decode("utf-8"))
            record["ok"] = True
    except urllib.error.HTTPError as error:
        record["http_status"] = error.code
        record["error"] = {
            "type": "http_error", "message": str(error),
            "body_excerpt": error.read(2048).decode("utf-8", errors="replace"),
        }
    except (OSError, ValueError, TimeoutError, urllib.error.URLError) as error:
        record["error"] = {"type": type(error).__name__, "message": str(error)}
    record["received_at_utc"] = utc_now()
    record["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
    return record


def choose_current_market(markets: list, now: datetime) -> dict | None:
    candidates = []
    for market in markets:
        opened, closed = parse_time(market.get("open_time")), parse_time(market.get("close_time"))
        if (str(market.get("ticker", "")).startswith(SERIES + "-")
                and market.get("status") in ("active", "open")
                and opened and closed and opened <= now < closed):
            candidates.append(market)
    return min(candidates, key=lambda item: item["close_time"]) if candidates else None


def summarize_book(payload: dict) -> dict:
    """Derive asks using the opposite bid; absent liquidity stays unknown."""
    raw = payload.get("orderbook_fp")
    if not isinstance(raw, dict):
        return {"valid": False, "error": "Missing documented orderbook_fp payload"}
    parsed = {}
    invalid = 0
    for side in ("yes", "no"):
        levels = []
        for level in raw.get(side + "_dollars", []):
            if not isinstance(level, list) or len(level) < 2:
                invalid += 1
                continue
            price, size = decimal_value(level[0]), decimal_value(level[1])
            if price is None or size is None or not Decimal(0) <= price <= Decimal(1) or size < 0:
                invalid += 1
            elif size > 0:
                levels.append((price, size))
        parsed[side] = sorted(levels)
    result = {"valid": invalid == 0, "invalid_level_count": invalid, "sides": {}}
    for side, opposite in (("yes", "no"), ("no", "yes")):
        bid = parsed[side][-1] if parsed[side] else None
        opposite_bid = parsed[opposite][-1] if parsed[opposite] else None
        ask = (Decimal(1) - opposite_bid[0], opposite_bid[1]) if opposite_bid else None
        result["sides"][side] = {
            "bid_dollars": format(bid[0], "f") if bid else None,
            "bid_size_contracts": format(bid[1], "f") if bid else None,
            "ask_dollars": format(ask[0], "f") if ask else None,
            "ask_size_contracts": format(ask[1], "f") if ask else None,
            "spread_dollars": format(ask[0] - bid[0], "f") if ask and bid else None,
            "bid_levels_recorded": len(parsed[side]),
            "bid_depth_contracts_recorded": format(sum((x[1] for x in parsed[side]), Decimal(0)), "f"),
        }
    y, n = parsed["yes"], parsed["no"]
    result["crossed_book_observed"] = bool(y and n and y[-1][0] + n[-1][0] > 1)
    result["both_sides_have_liquidity"] = bool(y and n)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--duration", type=float, default=30, help="Total collection budget in seconds (1..3600; default 30)")
    parser.add_argument("--interval", type=float, default=2, help="Minimum interval between poll starts (0.5..60 seconds)")
    parser.add_argument("--timeout", type=float, default=8, help="Per-request socket timeout in seconds (0.2..15)")
    parser.add_argument("--stale-after", type=float, default=5, help="Flag slow requests after this many seconds; actual quote age remains unknown")
    parser.add_argument("--depth", type=int, default=0, help="Order-book levels per side: 0=all, or 1..100")
    parser.add_argument("--output", type=Path, default=None, help="New output directory (default: results/public_quotes_TIMESTAMP)")
    args = parser.parse_args()
    if not 1 <= args.duration <= 3600 or not 0.5 <= args.interval <= 60:
        parser.error("duration must be 1..3600 and interval 0.5..60 seconds")
    if not 0.2 <= args.timeout <= 15 or not 0 < args.stale_after <= 60 or not 0 <= args.depth <= 100:
        parser.error("timeout must be 0.2..15, stale-after >0..60, and depth 0..100")
    output = args.output or Path("results") / ("public_quotes_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    output.mkdir(parents=True, exist_ok=True)
    jsonl_path, summary_path = output / "observations.jsonl", output / "summary.json"
    if jsonl_path.exists() or summary_path.exists():
        parser.error("Output contains an existing run. Choose a new directory; runs are never overwritten.")
    started = time.monotonic()
    deadline = started + args.duration
    summary = {
        "schema_version": 2, "started_at_utc": utc_now(), "series": SERIES,
        "duration_budget_seconds": args.duration, "interval_seconds": args.interval,
        "scope": "kalshi_btc15m_only", "depth_requested": args.depth,
        "observations": 0, "valid_books": 0, "request_errors": 0,
        "market_rotations": 0, "tickers": [], "limitations": LIMITATIONS,
    }
    latencies, intervals = [], []
    previous_start, previous_ticker = None, None
    failure_streak = 0
    interrupted = False
    with jsonl_path.open("x", encoding="utf-8") as stream:
        def emit(record: dict) -> None:
            stream.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")
            stream.flush()
        emit({"record_type": "session_start", **summary})
        try:
            while time.monotonic() < deadline - 0.05:
                poll_start = time.monotonic()
                gap = poll_start - previous_start if previous_start is not None else None
                previous_start = poll_start
                if gap is not None:
                    intervals.append(gap)
                record = {
                    "record_type": "observation", "sequence": summary["observations"] + 1,
                    "poll_started_at_utc": utc_now(),
                    "seconds_since_previous_poll_start": round(gap, 6) if gap is not None else None,
                }
                metadata = http_get(MARKETS_URL, "kalshi_open_markets", deadline, args.timeout)
                record["market_metadata_request"] = metadata
                market = None
                if metadata["ok"] and isinstance(metadata.get("data"), dict):
                    market = choose_current_market(metadata["data"].get("markets", []), datetime.now(timezone.utc))
                if market:
                    ticker = market["ticker"]
                    record["selected_ticker"] = ticker
                    if ticker != previous_ticker:
                        emit({"record_type": "market_selection", "received_at_utc": utc_now(),
                              "previous_ticker": previous_ticker, "ticker": ticker,
                              "open_time": market["open_time"], "close_time": market["close_time"]})
                        if previous_ticker is not None:
                            summary["market_rotations"] += 1
                        previous_ticker = ticker
                        summary["tickers"].append(ticker)
                    url = KALSHI_BASE + "/markets/" + urllib.parse.quote(ticker, safe="") + "/orderbook?depth=" + str(args.depth)
                    record["orderbook_request"] = http_get(url, "kalshi_orderbook", deadline, args.timeout)
                else:
                    record["market_selection_error"] = "No current active market with open_time <= local_UTC < close_time; no cached market reused"
                book = record.get("orderbook_request", {})
                if book.get("ok") and isinstance(book.get("data"), dict):
                    record["book_quotes"] = summarize_book(book["data"])
                    summary["valid_books"] += int(record["book_quotes"]["valid"])
                assembled = datetime.now(timezone.utc)
                components = [metadata] + ([book] if book else [])
                record["assembled_at_utc"] = assembled.isoformat(timespec="microseconds").replace("+00:00", "Z")
                record["freshness"] = {
                    "kalshi_exchange_quote_timestamp": None,
                    "kalshi_quote_age_seconds": None,
                    "kalshi_quote_stale": None,
                    "quote_age_reason": "REST book has no exchange-event timestamp; successful receipt does not prove quote freshness",
                    "components_not_atomic": True,
                    "slow_request_sources": [r["source"] for r in components if (r.get("latency_ms") or 0) > args.stale_after * 1000],
                }
                if market:
                    remaining = (parse_time(market["close_time"]) - assembled).total_seconds()
                    record["seconds_to_close_at_assembly"] = round(remaining, 6)
                    record["freshness"]["market_closed_during_poll"] = remaining <= 0
                errors = sum(not r["ok"] for r in components)
                summary["request_errors"] += errors
                failure_streak = min(failure_streak + 1, 5) if errors else 0
                latencies.extend(r["latency_ms"] for r in components if r.get("latency_ms") is not None)
                record["next_poll_backoff_seconds"] = min(30, args.interval * (2 ** failure_streak)) if errors else args.interval
                summary["observations"] += 1
                emit(record)
                pause = min(deadline - time.monotonic(), record["next_poll_backoff_seconds"] - (time.monotonic() - poll_start))
                if pause > 0:
                    time.sleep(pause)
        except KeyboardInterrupt:
            interrupted = True
        summary.update({
            "ended_at_utc": utc_now(), "elapsed_seconds": round(time.monotonic() - started, 3),
            "interrupted": interrupted, "collection_stopped": True,
            "request_latency_ms_median": round(statistics.median(latencies), 3) if latencies else None,
            "request_latency_ms_max": max(latencies) if latencies else None,
            "poll_start_gap_seconds_median": round(statistics.median(intervals), 6) if intervals else None,
            "poll_start_gap_seconds_max": round(max(intervals), 6) if intervals else None,
            "observations_file": str(jsonl_path.resolve()),
        })
        emit({"record_type": "session_end", **summary})
    with summary_path.open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps(summary, indent=2))
    return 0 if summary["valid_books"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
