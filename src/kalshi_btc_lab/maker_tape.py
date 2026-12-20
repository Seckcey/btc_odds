"""Streaming, network-free reconstruction of one completed maker observation."""
from __future__ import annotations

import gzip
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .orderbook import OrderBookState
from .time_utils import parse_utc


class TapeUnavailable(ValueError):
    """A fixed, customer-safe reason why the raw evidence is insufficient."""


def _records(root, ticker, opened, deadline, stream):
    day = (opened - timedelta(days=1)).date()
    # Include the next day to obtain a continuity witness across midnight.
    while day <= (deadline + timedelta(days=1)).date():
        base = root / f"date={day}" / f"market={ticker}" / f"{stream}.jsonl"
        path = base if base.is_file() else base.with_suffix(".jsonl.gz")
        if path.is_file():
            opener = gzip.open if path.suffix == ".gz" else open
            try:
                with opener(path, "rb") as source:
                    # Freeze the current uncompressed file extent. Ignore an unfinished tail.
                    limit = path.stat().st_size if path.suffix != ".gz" else None
                    consumed = 0
                    while True:
                        line = source.readline(4 * 1024 * 1024 + 1)
                        if not line:
                            break
                        consumed += len(line)
                        if limit is not None and consumed > limit:
                            break
                        if len(line) > 4 * 1024 * 1024:
                            raise TapeUnavailable("Malformed tape")
                        if not line.endswith(b"\n"):
                            break
                        try:
                            row = json.loads(line)
                        except (ValueError, UnicodeError):
                            raise TapeUnavailable("Malformed tape") from None
                        if not isinstance(row, dict):
                            raise TapeUnavailable("Malformed tape")
                        yield row
            except (OSError, EOFError):
                raise TapeUnavailable("Unreadable tape") from None
        day += timedelta(days=1)


def _fresh(book, at):
    received = parse_utc(book.local_received_at_utc)
    if received is None or not book.exchange_ts_ms:
        raise TapeUnavailable("Missing book timestamp")
    lag = at.timestamp() - book.exchange_ts_ms / 1000
    if lag < -.25:
        raise TapeUnavailable("Future book data")
    if (at - received).total_seconds() > 1.5 or lag > 1.5:
        raise TapeUnavailable("Stale book data")


def _usable(book):
    if not book.is_usable or book.invalid_levels_count:
        raise TapeUnavailable("Degraded book data")
    if book.crossed_book:
        raise TapeUnavailable("Crossed book data")


def observe(root: Path, ticker: str, opened: datetime, signal: datetime,
            arrival: datetime, deadline: datetime, *, queue_side: str | None = None):
    """Return detached signal/arrival books and qualified public prints.

    The signal must name an evaluated raw boundary exactly. A subsequent continuous
    book frame witnesses coverage through deadline; silence between frames alone is
    not a gap. Freshness is checked at signal and arrival, not on silent resting time.
    Only one ladder and the requested interval's prints are retained in memory.
    """
    if (queue_side not in (None, "yes", "no") or not re.fullmatch(r"[A-Za-z0-9_-]+", ticker)
            or any(t.tzinfo is None for t in (opened, signal, arrival, deadline))
            or not opened <= signal <= arrival < deadline):
        raise TapeUnavailable("Invalid observation window")
    opened, signal, arrival, deadline = (t.astimezone(timezone.utc) for t in (opened, signal, arrival, deadline))
    book = OrderBookState(ticker)
    identity = previous = previous_exchange = None
    previous_proc = previous_mono = None
    fault = "Missing book snapshot"
    signal_book = arrival_book = None
    covered = False
    signal_session = None
    fee = None
    changes = []
    queue_price = None
    try:
        for row in _records(root, ticker, opened, deadline, "orderbook_ws"):
            at = parse_utc(row.get("received_at_utc"))
            data = row.get("ws_message", {})
            msg = data.get("msg", {})
            if at is None:
                raise TapeUnavailable("Missing book timestamp")
            kind, seq = data.get("type"), data.get("seq")
            current = (row.get("session_id"), data.get("sid"), row.get("l2_clear_gen"))
            snapshot = kind == "orderbook_snapshot"
            if snapshot and at <= signal and signal_book is None:
                # A newer snapshot supersedes unrelated, broken earlier history.
                fault = None
                previous = previous_exchange = previous_proc = previous_mono = None
                identity = current
                book = OrderBookState(ticker)
                fee = None
            if identity is None:
                continue
            if (current != identity or None in current or not current[0]
                    or type(seq) is not int or msg.get("market_ticker") != ticker
                    or (previous is not None and at < previous)):
                fault = "Book continuity gap"
            if (row.get("ticker_active") is not True or row.get("sid_seq_rejected")
                    or row.get("batch_post_degraded") or row.get("eval_outcome") == "batch_interrupted"):
                fault = "Degraded book data"
            proc, mono = row.get("adapter_proc_seq"), row.get("adapter_mono_ns")
            if (type(proc) is not int or type(mono) is not int
                    or (previous_proc is not None and proc <= previous_proc)
                    or (previous_mono is not None and mono < previous_mono)):
                fault = "Book continuity gap"
            if previous is not None and seq != book.last_seq + 1:
                fault = "Book sequence gap"
            if snapshot:
                book.apply_ws_snapshot(msg, seq=seq, received_at_utc=row["received_at_utc"], envelope=data)
            elif kind != "orderbook_delta" or not book.apply_ws_delta(
                    msg, seq=seq, received_at_utc=row["received_at_utc"], envelope=data):
                fault = "Book sequence gap"
            exchange = book.exchange_ts_ms
            if at < signal:
                # Reconstruct earlier prices by partition and sequence. The
                # snapshot uses sending time, deltas use matching-engine time.
                # Check age at the decision and through the observation.
                pass
            elif exchange is None:
                fault = "Missing book timestamp"
            elif previous is not None and previous >= signal and previous_exchange is not None and exchange < previous_exchange:
                fault = "Book continuity gap"
            elif exchange / 1000 - at.timestamp() > .25:
                fault = "Future book data"
            elif at.timestamp() - exchange / 1000 > 1.5:
                fault = "Stale book data"
            previous, previous_exchange = at, exchange
            previous_proc, previous_mono = proc, mono
            boundary = row.get("batch_eval_boundary") is True
            if at >= signal and fault:
                raise TapeUnavailable(fault)
            if boundary:
                if "eval_fee_confirmed" in row:
                    fee = Decimal(str(row.get("eval_fee_multiplier"))) if row["eval_fee_confirmed"] is True else None
                if at >= signal and fee != 1:
                    raise TapeUnavailable("Unconfirmed fee terms")
                if at >= signal:
                    _usable(book)
            if signal_book is None and at == signal and boundary:
                if row.get("eval_outcome") not in ("evaluated", "coalesced_skip") or row.get("eval_schema_version") != 2:
                    raise TapeUnavailable("Signal was not evaluated")
                gate, done = row.get("eval_gate_mono_ns"), row.get("eval_completed_mono_ns")
                if row.get("eval_outcome") == "evaluated" and (type(gate) is not int or type(done) is not int or not mono <= gate <= done):
                    raise TapeUnavailable("Invalid evaluation timing")
                _fresh(book, signal)
                signal_book = book.immutable_copy()
                signal_session = current[0]
                if queue_side:
                    bid = signal_book.best_bid_level(queue_side)
                    queue_price = bid[0] if bid else None
            event = (datetime.fromtimestamp(exchange / 1000, timezone.utc)
                     if signal_book is not None and exchange else None)
            if signal_book is not None and event is not None and event <= arrival:
                arrival_book = book.immutable_copy()
            if queue_side and signal_book is not None and boundary and event is not None and arrival < event <= deadline:
                asks = book.asks_ascending(queue_side)
                changes.append((event, dict(book.bids_descending(queue_side)).get(queue_price, Decimal(0)),
                                asks[0][0] if asks else None, asks[0][1] if asks else Decimal(0)))
            if event is not None and event > deadline:
                covered = True
                break
    except TapeUnavailable:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        raise TapeUnavailable("Malformed book data") from None
    if signal_book is None:
        raise TapeUnavailable("Missing evaluated signal")
    if arrival_book is None or not covered:
        raise TapeUnavailable("Incomplete book coverage")
    _usable(arrival_book)
    _fresh(arrival_book, arrival)
    prints, seen = [], {}
    anchor = None
    last_trade = last_received = last_seq = None
    trade_sid = None
    trade_covered = False
    for row in _records(root, ticker, opened, deadline, "trades_ws"):
        try:
            received = parse_utc(row.get("received_at_utc"))
            envelope = row["ws_message"]
            msg = envelope["msg"]
            raw_ts = msg.get("ts_ms")
            if type(raw_ts) is not int:
                raise TapeUnavailable("Invalid trade data")
            at = datetime.fromtimestamp(raw_ts / 1000, timezone.utc)
            side = msg.get("taker_outcome_side", msg.get("taker_side"))
            price, no_price, count = (Decimal(str(msg[k])) for k in ("yes_price_dollars", "no_price_dollars", "count_fp"))
            trade_id = msg.get("trade_id")
            seq, sid = envelope.get("seq"), envelope.get("sid")
            if (received is None or row.get("session_id") != signal_session
                    or envelope.get("type") != "trade" or type(seq) is not int or type(sid) is not int
                    or msg.get("market_ticker") != ticker or not isinstance(trade_id, str) or not trade_id
                    or side not in ("yes", "no") or not all(x.is_finite() for x in (price, no_price, count))
                    or not 0 <= price <= 1 or price + no_price != 1 or count <= 0
                    or type(msg.get("is_block_trade")) is not bool
                    or not -.25 <= (received - at).total_seconds() <= 1.5):
                if received is None or received >= arrival or at >= arrival:
                    raise TapeUnavailable("Invalid trade data")
                anchor = None
                continue
            signature = (at, side, price, count, msg["is_block_trade"])
            if at <= arrival and (last_trade is None or last_trade <= arrival):
                # Only continuity from the latest preceding witness is relevant.
                anchor = at
                last_trade, last_received, last_seq, trade_sid = at, received, seq, sid
                seen = {trade_id: signature}
                continue
            if anchor is None and at > arrival:
                raise TapeUnavailable("Incomplete trade coverage")
            if anchor is not None:
                if (sid != trade_sid or at < last_trade or received < last_received):
                    raise TapeUnavailable("Trade continuity gap")
                if seq == last_seq and seen.get(trade_id) == signature:
                    continue
                if seq != last_seq + 1:
                    raise TapeUnavailable("Trade sequence gap")
            last_trade, last_received, last_seq, trade_sid = at, received, seq, sid
            if at <= arrival:
                anchor = at
                seen = {trade_id: signature}
                continue
            if trade_id in seen and seen[trade_id] != signature:
                raise TapeUnavailable("Conflicting trade data")
            if arrival < at <= deadline and not msg["is_block_trade"] and trade_id not in seen:
                prints.append((at, side, price, count))
            seen[trade_id] = signature
            if at > deadline:
                trade_covered = True
                break
        except TapeUnavailable:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, OSError):
            if anchor is not None:
                raise TapeUnavailable("Invalid trade data") from None
            continue
    if anchor is None:
        raise TapeUnavailable("Missing trade evidence")
    if not trade_covered:
        raise TapeUnavailable("Incomplete trade coverage")
    prints.sort(key=lambda item: item[0])
    result = (signal_book, arrival_book, prints)
    return (*result, changes) if queue_side else result
