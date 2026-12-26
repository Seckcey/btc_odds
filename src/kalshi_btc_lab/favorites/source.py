"""Read-only access to what the collector already records. Every read is bounded by what was known at the cutoff.

This is the only module that knows the collector's files and tables. It opens the database read-only for one
short query at a time, and it never locks, renames or writes an input file.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D
import gzip
import json
import zlib

from ..collectors.ws_adapter import parse_cfbenchmarks_value_message, validated_brti_observation
from ..discovery.source import reader
from ..economics import to_decimal
from ..lab_plan import boundary
from ..quiet_worker import TICKER
from ..storage import normalized_terminal_market_result
from ..time_utils import parse_utc, utc_iso
from .recipes import BEFORE_CLOSE, MAX_BRTI_AGE, ROUND

MAX_LINE = 4 * 1024 * 1024
# Damage is permanent. Any other read error may pass, so it stops the work instead of excluding a game.
DAMAGED = (gzip.BadGzipFile, EOFError, zlib.error)
COLUMNS = "ticker,open_time,close_time,status,result,settlement_ts,floor_strike_text,strike_type,source_kind"
SECOND = timedelta(seconds=1)


def _second(at):
    """The text of a whole second. It sorts before every way of writing a moment within that second."""
    return utc_iso(at)[:19]


class NotReady(Exception):
    """The collector is still writing or sealing this recording. Try again later."""


@dataclass(frozen=True)
class Tick:
    source_ms: int
    received: datetime
    price: D


# Index prices

def fresh(tick, cutoff):
    """Known by the cutoff on both clocks, and recent on both."""
    source_age = round(cutoff.timestamp() * 1000) - tick.source_ms
    limit = MAX_BRTI_AGE.total_seconds() * 1000
    return 0 <= source_age <= limit and timedelta(0) <= cutoff - tick.received <= MAX_BRTI_AGE


def choose(ticks, cutoff):
    """The newest index price known at the cutoff. The first copy of a repeated tick counts."""
    return max((t for t in ticks if fresh(t, cutoff)),
               key=lambda t: (t.source_ms, -t.received.timestamp()), default=None)


def _tick(parsed):
    if not parsed or not parsed["source_ts_valid"]:
        return None
    return Tick(parsed["source_ts_ms"], parse_utc(parsed["received_at_utc"]), to_decimal(parsed["value"]))


def recorded_tick(row):
    """Validate one raw frame with the collector's own rules."""
    try:
        return _tick(parse_cfbenchmarks_value_message(
            row["ws_message"], received_at_utc=row["received_at_utc"], raw_json_text="-"))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def recent_ticks(root, cutoff, back=MAX_BRTI_AGE):
    """Ticks from the collector's six-hour table, none of them received after the cutoff.

    As text, 05:10:00Z sorts after 05:10:00.000000Z. The query therefore compares whole seconds, which sort the same
    in every format, and the exact limit is applied to the parsed time.
    """
    with closing(reader(root / "state/kalshi_lab.sqlite3")) as db:
        rows = db.execute(
            "SELECT index_id,channel,source_ts_ms,received_at_utc,value,avg_60s_value,raw_json FROM brti_observations "
            "WHERE received_at_utc>=? AND received_at_utc<? ORDER BY received_at_utc,id",
            (_second(cutoff - back), _second(cutoff + SECOND))).fetchall()
    ticks = (_tick(validated_brti_observation(dict(row))) for row in rows)
    return [t for t in ticks if t and t.received <= cutoff]


def next_cutoff(at):
    cutoff = boundary(at) + ROUND - BEFORE_CLOSE
    return cutoff if at <= cutoff else cutoff + ROUND


class Ticks:
    """One pass over a day of raw index frames answers every cutoff of that day."""

    def __init__(self, root):
        self.root = root
        self.day = self.through = None
        self.growing = False
        self.found = {}

    def at(self, cutoff):
        if cutoff.date() != self.day or (self.growing and (self.through is None or cutoff > self.through)):
            self._load(cutoff.date())
        return self.found.get(cutoff)

    def _load(self, day):
        self.day = None
        found, through = {}, None
        growing = _base(self.root, day, "_global", "brti_ws").is_file()
        try:
            for row in lines(self.root, day, "_global", "brti_ws"):
                received = parse_utc(row.get("received_at_utc"))
                if not received:
                    continue
                through = max(through or received, received)
                cutoff = next_cutoff(received)
                if cutoff - received <= MAX_BRTI_AGE and (tick := recorded_tick(row)):
                    best = choose([t for t in (found.get(cutoff), tick) if t], cutoff)
                    if best:
                        found[cutoff] = best
        except DAMAGED:
            # An unreadable day proves nothing about any of its games.
            found = {}
        self.day, self.found, self.through, self.growing = day, found, through, growing


# Raw recordings

def _base(root, day, folder, stream):
    return root / "raw" / f"date={day}" / f"market={folder}" / f"{stream}.jsonl"


def _names(base):
    names = {p.name for p in base.parent.glob(base.name + "*")}
    if any(".sealing." in n or ".gz.tmp." in n for n in names):
        raise NotReady
    return names


def lines(root, day, folder, stream):
    """Every complete record of one stream, sealed part first. A torn last line is not evidence."""
    base = _base(root, day, folder, stream)
    before = _names(base)
    for path in (base.with_suffix(".jsonl.gz"), base):
        if path.name not in before:
            continue
        try:
            handle = (gzip.open if path.suffix == ".gz" else open)(path, "rb")
        except FileNotFoundError:
            raise NotReady from None
        with handle:
            while line := handle.readline(MAX_LINE + 1):
                if not line.endswith(b"\n"):
                    break
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    if _names(base) != before:
        # The collector sealed the file during this read, so part of it may have been skipped.
        raise NotReady


def sealed(root, market):
    """True for a complete book archive, False while the collector may still add to it, None if there is none."""
    base = _base(root, parse_utc(market["open_time"]).date(), market["ticker"], "orderbook_ws")
    try:
        names = _names(base)
    except NotReady:
        return False
    if base.name in names:
        return False
    return True if base.name + ".gz" in names else None


def strike_value(raw):
    try:
        value = None if raw in (None, "") or isinstance(raw, bool) else to_decimal(raw)
    except ValueError:
        return None
    return value if value is not None and value > 0 else None


def strike_asof(root, market, cutoff):
    """The price to beat stored with the last REST book received by the cutoff, not today's market row."""
    strike = None
    for row in lines(root, parse_utc(market["open_time"]).date(), market["ticker"], "orderbook_rest"):
        received = parse_utc(row.get("received_at_utc"))
        if not received:
            continue
        if received > cutoff:
            break
        strike = strike_value(row.get("market_floor_strike")) or strike
    return strike


# Market records

def is_game(row):
    opened, closed = parse_utc(row["open_time"]), parse_utc(row["close_time"])
    return bool(TICKER.fullmatch(row["ticker"]) and opened and closed and opened == boundary(opened)
                and closed - opened == ROUND)


def cutoff_of(row):
    return parse_utc(row["close_time"]) - BEFORE_CLOSE


def official(row):
    """The exchange's final result and settlement time. A provisional result does not count.

    A missing time, or one from before the close, is unknown. It is never replaced by the close, because the money
    was not there yet at the close and the next purchase must not spend it early.
    """
    result = normalized_terminal_market_result(row)
    if not result:
        return None, None
    at, closed = parse_utc(row["settlement_ts"]), parse_utc(row["close_time"])
    return result, at if at and closed and at >= closed else None


def imported(row):
    """A market that only an old package knows. The collector never watched it, so no recording can still arrive."""
    return row["source_kind"] == "historical_package"


def _rows(root, sql, args):
    with closing(reader(root / "state/kalshi_lab.sqlite3")) as db:
        return [dict(r) for r in db.execute(f"SELECT {COLUMNS} FROM markets {sql}", args)]


def game(root, ticker):
    return next(iter(_rows(root, "WHERE ticker=?", (ticker,))), None)


def current_game(root, now):
    following = _second(now + SECOND)
    rows = _rows(root, "WHERE open_time<? AND close_time>=? AND status='active' ORDER BY open_time DESC LIMIT 1",
                 (following, following))
    return next((r for r in rows if is_game(r)), None)


def position(row):
    """The chronological place of a market. Both timestamp formats share these first 19 characters."""
    return row["open_time"][:19], row["ticker"]


def games(root, before, after=("", ""), limit=100):
    """Markets that opened before a moment, oldest first, resuming after a position."""
    return _rows(root, "WHERE ticker LIKE 'KXBTC15M-%' AND substr(open_time,1,19)<? "
                 "AND (substr(open_time,1,19),ticker)>(?,?) ORDER BY substr(open_time,1,19),ticker LIMIT ?",
                 (_second(before), *after, limit))
