"""Replay recorded games strictly in order. The past ends where the forward experiment begins."""
from __future__ import annotations

from datetime import timedelta

from ..time_utils import parse_utc
from . import source
from .execution import play, replay

# A closed game normally settles and seals within minutes. After a day its evidence is treated as final.
GRACE = timedelta(days=1)


class History:
    def __init__(self, root, ledger, checkpoint=lambda: None):
        self.root, self.ledger, self.checkpoint = root, ledger, checkpoint
        self.ticks = source.Ticks(root)
        self.after = ledger.last()
        self.state = "Starting"

    def step(self, now):
        """Work through one batch. False means there is nothing to do until more evidence arrives."""
        rows = source.games(self.root, self.ledger.boundary, self.after)
        if not rows:
            self.settle(now)
            self.state = "Waiting for official results" if self.ledger.open_tickers() else "Up to date"
            return False
        self.state = "Replaying recorded games"
        for row in rows:
            try:
                if not self.ledger.has(row["ticker"]):
                    self.judge(row, now)
            except source.NotReady:
                # A later game must not overtake this one, because its budget depends on this result.
                self.state = "Waiting for the next recording to finish"
                return False
            self.after = source.position(row)
            self.checkpoint()
        return True

    def settle(self, through):
        """Release money only when the exchange had settled the game by this moment."""
        for ticker in self.ledger.open_tickers():
            result, at = source.official(source.game(self.root, ticker))
            if result and at and at <= through:
                self.ledger.settle(ticker, result, at)

    def judge(self, row, now):
        if not source.is_game(row):
            self.ledger.record(row, "excluded", now, reason="schedule")
            return
        cutoff = source.cutoff_of(row)
        closed = parse_utc(row["close_time"])
        # Nothing more can arrive for an imported market, so it never holds up the games after it.
        waiting = now < closed + GRACE and not source.imported(row)
        # The result decides only whether this game can be scored. It is never passed to the decision.
        result, at = source.official(row)
        if not at:
            if waiting:
                raise source.NotReady
            # Without the payment time nobody can say which later purchases the money could fund. Assuming the close
            # would release it too early, so the game is left out for every wallet.
            self.ledger.record(row, "excluded", now, reason="settlement_time" if result else "unsettled")
            return
        tick = self.attempt(waiting, lambda: self.ticks.at(cutoff))
        strike = self.attempt(waiting, lambda: source.strike_asof(self.root, row, cutoff)) if tick else None

        def evidence():
            ready = source.sealed(self.root, row)
            if ready is False and waiting:
                raise source.NotReady
            if not ready:
                return None, None, "book_missing"
            try:
                watch = replay(self.root, row, self.checkpoint)
            except (ValueError, *source.DAMAGED):
                return None, None, "book_damaged"
            return watch.signal, watch.arrival, None

        if tick:
            self.settle(cutoff)
        play(self.ledger, row, tick, strike, evidence, now)

    @staticmethod
    def attempt(waiting, read):
        try:
            return read()
        except source.NotReady:
            if waiting:
                raise
        except source.DAMAGED:
            pass
        return None
