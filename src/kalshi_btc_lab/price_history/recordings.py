"""Reads the recorder's finished files. Nothing here can change them, and nothing here decides what counts.

Moments are whole microseconds since 1970, because one busy game has more than half a million of them.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from typing import NamedTuple

from ..collectors.ws_adapter import parse_cfbenchmarks_value_message
from ..discovery.source import reader
from ..economics import to_decimal
from ..favorites.source import COLUMNS, DAMAGED, NotReady, is_game, lines, sealed, strike_value
from ..start_reader import Retrying
from ..time_utils import parse_utc, utc_iso

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MICRO = timedelta(microseconds=1)
SECOND = 1_000_000
BEFORE = 90 * SECOND  # Prices from before the opening that the first samples look back at.
STREAMS = ("trades_ws", "trades_rest")


def micros(value):
    """The recorder writes every time in one format. Anything else takes the slow way."""
    try:
        return (datetime.fromisoformat(value) - EPOCH) // MICRO
    except (TypeError, ValueError):
        found = parse_utc(value)
        return (found - EPOCH) // MICRO if found else None


def moment(at):
    return EPOCH + timedelta(microseconds=at)


def iso(at):
    return None if at is None else utc_iso(moment(at))


class Tick(NamedTuple):
    """One price of the index that settles the game."""
    received: int
    own: int  # The index's own time.
    price: float
    average: float | None
    average_count: int | None
    settle: float | None
    settle_count: int | None


class Trade(NamedTuple):
    received: int
    own: int
    price: D  # What Up cost.
    contracts: D
    up: bool | None  # Whether the one who took the offer went for Up.
    block: bool


def _number(text):
    return None if text is None else float(text)


def _tick(row, received):
    try:
        found = parse_cfbenchmarks_value_message(row["ws_message"], received_at_utc=row["received_at_utc"], raw_json_text="-")
        if not found["source_ts_valid"]:
            return None
        return Tick(received, found["source_ts_ms"] * 1000, float(found["value"]), _number(found["avg_60s_value"]), found["avg_60s_window_size"],
                    _number(found["final_15m_avg_value"]), found["final_15m_window_size"])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


class _Day:
    def __init__(self):
        self.ticks, self.through, self.damaged, self.growing = [], 0, False, False


class Index:
    """Bitcoin's price, one whole day at a time, because all games of a day share one file."""

    def __init__(self, root):
        self.root, self.days = root, {}

    def between(self, start, end, checkpoint):
        """All prices received from start through end, and whether a damaged file hides some of them."""
        first, last = moment(start).date(), moment(end).date()
        ticks, damaged = [], False
        for day in (first, last) if first != last else (first,):
            found = self._day(day, end, checkpoint)
            ticks += [t for t in found.ticks if start <= t.received <= end]
            damaged |= found.damaged and found.through < end
        self.days = {day: kept for day, kept in self.days.items() if abs((day - last).days) <= 1}
        return ticks, damaged

    def _day(self, day, end, checkpoint):
        kept = self.days.get(day)
        if kept and not (kept.growing and kept.through <= end):
            return kept
        found = _Day()
        # Today's file still grows. What was read before stays, so only the new lines cost real work.
        done = kept.through if kept else 0
        found.ticks = list(kept.ticks) if kept else []
        folder = self.root / "raw" / f"date={day}" / "market=_global"
        found.growing = (folder / "brti_ws.jsonl").is_file() or not (folder / "brti_ws.jsonl.gz").is_file()
        found.through = done
        try:
            for number, row in enumerate(lines(self.root, day, "_global", "brti_ws")):
                if number % 5000 == 0:
                    checkpoint()
                received = micros(row.get("received_at_utc"))
                if received is None or received <= done:
                    continue
                found.through = max(found.through, received)
                if tick := _tick(row, received):
                    found.ticks.append(tick)
        except DAMAGED:
            found.damaged = True
        found.ticks.sort(key=lambda t: t.received)
        self.days[day] = found
        return found


def days(opened, closed):
    """The recorder files everything under the day on which it arrived. A game at midnight can have two."""
    return sorted({moment(opened - BEFORE).date(), moment(opened).date(), moment(closed).date()})


def _all(root, ticker, opened, closed, stream):
    for day in days(opened, closed):
        yield from lines(root, day, ticker, stream)


def recorded(root, ticker, opened, closed, stream):
    return any((root / "raw" / f"date={day}" / f"market={ticker}" / f"{stream}.jsonl{end}").is_file()
               for day in days(opened, closed) for end in ("", ".gz"))


def ready(root, market):
    """True once all order book files are packed, False while the recorder may still write, None if there is no file."""
    opened, closed = micros(market["open_time"]), micros(market["close_time"])
    found = [sealed(root, dict(market, open_time=f"{day}T00:00:00Z")) for day in days(opened, closed)]
    return False if False in found else True if True in found else None


def book(root, ticker, opened, closed):
    return _all(root, ticker, opened, closed, "orderbook_ws")


def targets(root, ticker, opened, closed):
    """Every new price to beat with the moment it first arrived, and whether a file is damaged."""
    found, damaged = [], False
    try:
        for row in _all(root, ticker, opened, closed, "orderbook_rest"):
            received, value = micros(row.get("received_at_utc")), strike_value(row.get("market_floor_strike"))
            if received is not None and value is not None:
                found.append((received, value))
    except DAMAGED:
        damaged = True
    found.sort(key=lambda pair: pair[0])
    return [pair for i, pair in enumerate(found) if i == 0 or pair[1] != found[i - 1][1]], damaged


def _trade(msg, received):
    raw = msg.get("ts_ms")
    own = raw * 1000 if type(raw) is int else micros(msg.get("created_time") or msg.get("ts"))
    price, contracts = to_decimal(msg.get("yes_price_dollars")), to_decimal(msg.get("count_fp") or msg.get("count"))
    if own is None or not 0 <= price <= 1 or contracts <= 0:
        raise ValueError
    side = msg.get("taker_outcome_side") or msg.get("taker_side")
    return Trade(received, own, price, contracts, {"yes": True, "no": False}.get(side), bool(msg.get("is_block_trade")))


def trades(root, ticker, opened, closed):
    """Each trade once, with its earliest arrival, in the order of arrival. None if they are unknown. And whether a file is damaged."""
    if not any(recorded(root, ticker, opened, closed, stream) for stream in STREAMS):
        return None, False
    found = {}
    try:
        for stream in STREAMS:
            for row in _all(root, ticker, opened, closed, stream):
                received = micros(row.get("received_at_utc"))
                # Kalshi lists the newest trade first.
                many = [row.get("ws_message", {}).get("msg", {})] if stream == "trades_ws" else reversed(row.get("trades") or [])
                for msg in many:
                    try:
                        trade = _trade(msg, received)
                        key = msg["trade_id"]
                    except (KeyError, TypeError, ValueError, AttributeError):
                        continue
                    if received is not None and (key not in found or received < found[key].received):
                        found[key] = trade
    except DAMAGED:
        return None, True
    return sorted(found.values(), key=lambda t: t.received), False


# The recorder's database

def ask(root, question, args=()):
    with closing(Retrying(reader(root / "state/kalshi_lab.sqlite3"))) as db:
        return [dict(row) for row in db.execute(question, args)]


def markets(root, opened):
    """The 15-minute games on record for one opening time. There should be exactly one."""
    start, end = (utc_iso(moment(at))[:19] for at in (opened, opened + SECOND))
    return [row for row in ask(root, f"SELECT {COLUMNS} FROM markets WHERE open_time>=? AND open_time<?", (start, end)) if is_game(row)]


def outcomes(root, tickers):
    marks = ",".join("?" * len(tickers))
    return ask(root, f"SELECT {COLUMNS},expiration_value_text,volume_fp FROM markets WHERE ticker IN ({marks})", tickers)


def first_day(root):
    """The oldest day with recordings, as a moment."""
    found = []
    for path in (root / "raw").glob("date=*"):
        try:
            found.append(date.fromisoformat(path.name[5:]))
        except ValueError:
            continue
    return (datetime.combine(min(found), datetime.min.time(), timezone.utc) - EPOCH) // MICRO if found else None
