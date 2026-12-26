"""Follow one game's order book from start to end and keep what the seventeen recipes need of it."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from ..favorites.execution import UNPROVEN, NoQuotes, View, Watch as OneCutoff
from ..favorites.recipes import DEADLINE, LATENCY_MS, VISIBLE
from ..quiet_worker import Round
from ..time_utils import parse_utc
from .recipes import MINUTES

LATENCY = timedelta(milliseconds=LATENCY_MS)
# A break this long can hide a lower bid, so the lowest bid of that time is unknown.
HOLE = timedelta(seconds=5)


class Pair:
    """The standing books at a minute end and when an order sent then would arrive.

    As in the five-minute favorites, a kept book counts only after the very next frame has shown, in time and on the
    same connection, that no update was lost. That frame's own prices are never used.
    """

    def __init__(self, at):
        self.at, self.due, self.limit = at, at + LATENCY, at + DEADLINE
        self.signal = self.arrival = None
        # Kept books that still need their next frame, and anything that broke while the order was on its way.
        self.waiting, self.trouble = [], None

    def ready(self, name):
        return getattr(self, name) is not None and name not in self.waiting

    @property
    def done(self):
        return self.ready("signal") and self.ready("arrival")

    def judge(self, why, ts=None):
        """Apply what the next frame showed to every book that was waiting for it."""
        for name in self.waiting:
            # A frame from before the instant that reaches the disk this late was missing from the kept book.
            early = ts and ts <= (self.at if name == "signal" else self.due)
            setattr(self, name, replace(getattr(self, name), why="late" if early else why))
        self.waiting.clear()

    def spoil(self, why):
        """A break between the minute end and arrival cancels the order, even if a new book follows in time."""
        if self.signal and self.arrival is None:
            self.trouble = self.trouble or why


class Watch(Round):
    """The practice reader's continuity checks, with a pair of books for every minute and the best bids in between."""

    # One book is trustworthy under the same conditions as in the five-minute favorites.
    prompt, problem = OneCutoff.prompt, OneCutoff.problem

    def __init__(self, market):
        super().__init__(market, [])
        self.quotes = NoQuotes()
        self.pairs = {m: Pair(self.opened + timedelta(minutes=m)) for m in MINUTES}
        self.ahead = list(self.pairs.values())
        # One row for each change of the best bids: time, Up, Down.
        self.bids = []
        # The latest moment with a continuous book, and the breaks that were too long.
        self.steady, self.holes = self.opened, []

    def keep(self, pair, name, why=None):
        why = why or self.problem()
        if not why:
            pair.waiting.append(name)
        setattr(pair, name, View(self.book.immutable_copy(), self.fee, why or UNPROVEN))

    def capture(self, through):
        """Freeze each book once the timeline has passed its instant. Nothing later can replace it."""
        for pair in self.ahead:
            if through <= pair.at:
                break
            if pair.signal is None:
                self.keep(pair, "signal")
            if pair.arrival is None and through > pair.due:
                self.keep(pair, "arrival", pair.trouble)
            if through > pair.limit:
                # Live decisions end here, so a later frame proves nothing in a replay either.
                pair.waiting.clear()
        while self.ahead and self.ahead[0].done:
            self.ahead.pop(0)

    def judge(self, why, ts=None):
        for pair in self.ahead:
            pair.judge(why, ts)

    def spoil(self, why):
        for pair in self.ahead:
            pair.spoil(why)

    def gap(self, at=None):
        super().gap(at)
        self.judge("book_gap")
        self.spoil("book_gap")

    def consume(self, rec, now):
        ts = parse_utc(rec["received_at_utc"])
        if ts and ts <= now:
            self.capture(ts)
        connection, seq = self.connection, self.book.last_seq
        super().consume(rec, now)
        if self.connection is None:
            return None
        if connection != self.connection:
            broken = "book_gap"
        else:
            broken = None if self.book.last_seq == seq + 1 else UNPROVEN
        self.judge(broken or (None if self.prompt else "book_stale"), ts)
        confirmed = rec.get("batch_eval_boundary") is True
        if broken:
            self.spoil(broken)
        elif confirmed:
            for pair in self.ahead:
                if pair.signal and self.fee != pair.signal.fee:
                    pair.spoil("fee_changed" if self.fee else "fee_unconfirmed")
        if broken and ts - self.steady > HOLE:
            self.holes.append((self.steady, ts))
        self.steady = max(self.steady, ts)
        if confirmed and self.book.is_usable and not self.book.crossed_book:
            bids = tuple(level and level[0] for level in map(self.book.best_bid_level, ("yes", "no")))
            if not self.bids or self.bids[-1][1:] != bids:
                self.bids.append((ts, *bids))
        return None

    def lowest(self, side, start, end):
        """The lowest best bid of one side that stood at any time from start to end. None if part of it is unknown."""
        start = max(start, self.opened)
        if any(a < end and b > start for a, b in self.holes):
            return None
        column = 1 if side == "yes" else 2
        standing = next((row[column] for row in reversed(self.bids) if row[0] <= start), None)
        found = [row[column] for row in self.bids if start < row[0] <= end] + [standing]
        known = [price for price in found if price is not None]
        return min(known) if known else None

    def caught_up(self, now):
        self.capture(now - VISIBLE)
