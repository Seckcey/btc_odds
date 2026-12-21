"""Watch live games as they are recorded. A cutoff the worker did not see is a miss, never a late trade."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import time

from ..lab_plan import boundary
from ..quiet_worker import Tape
from ..time_utils import utc_iso, utc_now
from . import source
from .execution import UNPROVEN, Watch, play
from .history import GRACE
from .recipes import DEADLINE, VISIBLE

LOOK = timedelta(seconds=1)
UPKEEP = timedelta(seconds=10)
# The collector keeps recent index prices in its database for six hours.
HOT = timedelta(hours=5)


def near_cutoff(now, before=5, after=10):
    """Leave the moments around each cutoff free of other work."""
    return 600 - before <= (now - boundary(now)).total_seconds() <= 600 + after


class Forward:
    def __init__(self, root, ledger, *, clock=utc_now, gap_file=Path("/tmp/favorites-gap.json")):
        self.root, self.ledger, self.clock, self.gap_file = root, ledger, clock, gap_file
        self.tape = Tape()
        self.watch = self.facts = None
        self.next_look = self.next_upkeep = ledger.boundary
        self.swept = (utc_iso(ledger.boundary)[:19], "")

    @property
    def state(self):
        if self.watch:
            return "Watching the current game"
        return "Waiting for the first full game" if self.clock() < self.ledger.boundary else "Waiting for the next game"

    def close(self):
        self.tape.close()
        self.watch = self.facts = None

    def step(self):
        now = self.clock()
        if now >= self.next_look:
            self.next_look = now + LOOK
            self.look(now)
        if self.watch:
            # The shared reader stores only a disposable gap marker here.
            self.tape.drain(self.watch, self.root / "raw", self.gap_file)
            self.resolve()
        now = self.clock()
        if now >= self.next_upkeep and not near_cutoff(now):
            self.next_upkeep = now + UPKEEP
            self.settle(now)
            self.catch_up(now)

    def look(self, now):
        row = source.current_game(self.root, now)
        if row is None or source.parse_utc(row["open_time"]) < self.ledger.boundary:
            return
        # Check the time after the read. A price to beat learned after the cutoff never reaches the decision.
        if self.clock() > source.cutoff_of(row) or self.ledger.has(row["ticker"]):
            return
        if self.watch is None or self.watch.market["ticker"] != row["ticker"]:
            self.close()
            self.watch = Watch(row)
        self.facts = row

    def resolve(self):
        """Decide once both books are proven or one has failed, and every price known at the cutoff is on disk."""
        watch, now = self.watch, self.clock()
        late = now > watch.cutoff + DEADLINE
        if not late and (not watch.done or now < watch.cutoff + VISIBLE):
            return
        problem = None
        if late and not self.tape.handle and not watch.done:
            problem = "book_missing"
        elif late:
            # The whole tape was read and stayed silent, or the worker itself was slow.
            problem = UNPROVEN if watch.arrival and watch.waiting else "late"
        tick = source.choose(source.recent_ticks(self.root, watch.cutoff), watch.cutoff)
        # The read above can wait on the disk, so the deadline applies to the moment of the decision.
        if not problem and self.clock() > watch.cutoff + DEADLINE:
            problem = "late"
        play(self.ledger, self.facts, tick, source.strike_value(self.facts["floor_strike_text"]),
             lambda: (watch.signal, watch.arrival, problem), self.clock())
        self.close()

    def settle(self, now):
        for ticker in self.ledger.open_tickers():
            row = source.game(self.root, ticker)
            result, at = source.official(row) if row else (None, None)
            # Without a usable settlement time, the money counts from the moment the final result was seen.
            if result and source.parse_utc(row["close_time"]) <= (at or now) <= now:
                self.ledger.settle(ticker, result, at or now)

    def catch_up(self, now):
        """Count what was missed while the worker was away. These games can never be traded."""
        stop = time.monotonic() + 2
        for row in source.games(self.root, now, self.swept, limit=1000):
            # A long absence is worked off in short turns, so the live game always comes first.
            if time.monotonic() > stop:
                return
            if source.parse_utc(row["open_time"]) >= self.ledger.boundary and not self.ledger.has(row["ticker"]):
                if source.is_game(row) and now <= source.cutoff_of(row) + DEADLINE:
                    return
                if self.watch and self.watch.market["ticker"] == row["ticker"]:
                    return
                try:
                    self.miss(row, now)
                except source.NotReady:
                    return
            self.swept = source.position(row)

    def miss(self, row, now):
        if not source.is_game(row):
            self.ledger.record(row, "excluded", now, reason="schedule")
            return
        cutoff = source.cutoff_of(row)
        tick = source.choose(source.recent_ticks(self.root, cutoff), cutoff)
        if tick is None and now - cutoff > HOT:
            self.ledger.record(row, "excluded", now, reason="offline")
            return
        try:
            strike = source.strike_asof(self.root, row, cutoff) if tick else None
        except source.NotReady:
            if now < cutoff + GRACE:
                raise
            strike = None
        except source.DAMAGED:
            strike = None
        play(self.ledger, row, tick, strike, lambda: (None, None, "offline"), now)
