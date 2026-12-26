"""Decide once a minute while a game is recorded. A minute the worker did not see in time is never traded late."""
from __future__ import annotations

from datetime import timedelta
import logging
from pathlib import Path

from ..favorites import source
from ..favorites.recipes import DEADLINE, VISIBLE, YES_ABOVE
from ..quiet_worker import Tape
from ..time_utils import parse_utc, utc_now
from .execution import attempt
from .facts import judge, overpriced, upset
from .model import Index
from .recipes import MINUTES, RECIPES, to_buy, wishes
from .watch import Watch

LOG = logging.getLogger(__name__)
LOOK = timedelta(seconds=1)
UPKEEP = timedelta(seconds=10)
# The longest look back: sixteen games and the minutes of this one. The collector keeps six hours.
HISTORY = timedelta(hours=4, minutes=30)
# A price can reach the table a little after a newer one, so every read starts a little earlier than the last one ended.
OVERLAP = timedelta(seconds=30)


def near_minute(now, before=3, after=7):
    """Leave the moments around the end of a minute free of other work."""
    return (now.timestamp() + before) % 60 < before + after


def missed(orders, facts, reason):
    """What these orders would have bought, nobody can know."""
    return [dict(recipe=r.key, state="missed", side=facts.side, share=str(share), reason=reason) for r, share in orders]


class Game:
    """The game being watched, and how far it has been judged."""

    def __init__(self, row, seen, ledger):
        self.ticker, self.watch = row["ticker"], Watch(row)
        self.opened, self.minute = self.watch.opened, ledger.last_minute(row["ticker"]) + 1
        self.start = int(self.opened.timestamp())
        self.past, self.earlier = ledger.past(self.ticker), ledger.earlier(self.opened)
        self.strike = self.seen = self.lessons = None
        if self.past:
            # After a restart, the price to beat that this game was judged by goes on. It was known at the first of those minutes.
            self.strike, self.seen = next(iter(self.past.values())).strike, self.opened
        self.learn(row, seen)
        # What was known at the minute being worked on, and its orders that are still on their way.
        self.decision = None

    def learn(self, row, seen):
        """Remember the price to beat, and when both the price and which side wins above it were first on record."""
        self.row = row
        strike = source.strike_value(row["floor_strike_text"])
        if self.strike is None and strike is not None and row["strike_type"] in YES_ABOVE:
            self.strike, self.seen = float(strike), seen

    def before(self, index):
        """What the games before this one say. It cannot change during the game."""
        if self.lessons is None:
            self.lessons = upset(self.start, self.strike, self.earlier), overpriced(self.start, self.earlier, index)
        return self.lessons

    def next(self):
        """Go on to the next minute, and remember what was known at this one."""
        if self.decision and self.decision[0]:
            self.past[self.minute] = self.decision[0]
        self.minute, self.decision = self.minute + 1, None


class Forward:
    def __init__(self, root, ledger, *, clock=utc_now, tell=lambda **news: None, gap_file=Path("/tmp/value-gap.json")):
        """`tell` gets every decision as soon as it is saved, before its orders arrive."""
        self.root, self.ledger, self.clock, self.tell, self.gap_file = root, ledger, clock, tell, gap_file
        self.tape, self.index = Tape(), Index()
        self.game = self.through = self.news = None
        self.next_look = self.next_upkeep = ledger.boundary
        for ticker, minute, facts in ledger.unfinished():
            # The program stopped while these orders were on their way. What was decided and told stays as it is.
            ledger.finish(ticker, minute, clock(), missed(self.orders(ticker, minute, facts), facts, "late"))

    @property
    def state(self):
        if self.game:
            return "Watching the current game"
        return "Waiting for the first full game" if self.clock() < self.ledger.boundary else "Waiting for the next game"

    def close(self):
        self.tape.close()
        self.game = None

    def step(self):
        now = self.clock()
        if now >= self.next_look:
            self.next_look = now + LOOK
            self.look(now)
        if self.game:
            # The shared reader stores only a disposable gap marker here.
            self.tape.drain(self.game.watch, self.root / "raw", self.gap_file)
            self.resolve()
        self.pass_on()
        now = self.clock()
        if now >= self.next_upkeep and not near_minute(now):
            self.next_upkeep = now + UPKEEP
            self.settle(now)

    def look(self, now):
        row = source.current_game(self.root, now)
        if row is None or parse_utc(row["open_time"]) < self.ledger.boundary:
            return
        # The time after the read counts, so a price to beat is never treated as known too early.
        seen = self.clock()
        if self.game and self.game.ticker == row["ticker"]:
            self.game.learn(row, seen)
        elif self.ledger.last_minute(row["ticker"]) < MINUTES[-1]:
            self.close()
            self.game = Game(row, seen, self.ledger)

    def resolve(self):
        """Work through every minute that is over: decide on its book, then fill the orders from the next one."""
        game = self.game
        while game.minute in MINUTES:
            pair, now = game.watch.pairs[game.minute], self.clock()
            if now <= pair.at:
                return
            late = now > pair.limit
            if pair.signal is None:
                if late and not self.tape.handle:
                    self.ledger.record(game.ticker, game.opened, game.minute, now, reason="book_missing")
                    game.next()
                    continue
                return
            if game.decision is None:
                if not late and not pair.ready("signal"):
                    return
                tick = self.newest(pair.at, now)
                if tick is False:
                    return
                self.decide(game, pair, tick, late)
            facts, orders = game.decision
            if orders:
                if not late and not pair.ready("arrival"):
                    return
                bought = self.buy(game, pair, facts, orders, late)
                self.ledger.finish(game.ticker, game.minute, self.clock(), bought)
            game.next()
        self.close()

    def newest(self, at, now):
        """The newest index price known at a moment, None if it was too old, or False while it may still arrive."""
        ticks = source.recent_ticks(self.root, at, at - self.through + OVERLAP if self.through else HISTORY)
        for tick in ticks:
            self.index.add(round(tick.source_ms / 1000), float(tick.price))
        tick = source.choose(ticks, at)
        if now < at + VISIBLE and (tick is None or tick.source_ms < 1000 * (at.timestamp() - 1)):
            return False
        self.through = at
        return tick

    def decide(self, game, pair, tick, late):
        """Judge one minute from what was known when it ended. The result is saved for good, and only then told."""
        # A price to beat counts only if it was on record when the minute ended, also for a minute that is judged later.
        strike = game.strike if game.seen and game.seen <= pair.at else None
        reason = ("strike_type" if game.row["strike_type"] not in YES_ABOVE
                  else ("late" if late else "strike") if strike is None
                  else pair.signal.why or (None if tick else "brti"))
        facts = None
        if not reason:
            best = [level and level[0] for level in map(pair.signal.book.best_bid_level, ("yes", "no"))]
            facts = judge(
                game.minute, game.start, round(tick.source_ms / 1000), best, self.index, strike,
                lambda side, back: game.watch.lowest(side, pair.at - timedelta(seconds=back), pair.at),
                game.past, *game.before(self.index))
            if isinstance(facts, str):
                facts, reason = None, facts
        orders, now = self.orders(game.ticker, game.minute, facts) if facts else [], self.clock()
        self.ledger.record(
            game.ticker, game.opened, game.minute, now, reason=reason or ("late" if late else None), facts=facts,
            entries=missed(orders, facts, "late") if late else None if orders else ())
        game.decision = facts, [] if late else orders
        if not late:
            self.news = pair.limit, dict(row=game.row, minute=game.minute, at=pair.at, now=now, facts=facts, reason=reason,
                                         wanted=wishes(facts) if facts else {})
            self.pass_on()

    def orders(self, ticker, minute, facts):
        """What each recipe spends at this minute, after what it already bought in this game."""
        wanted = wishes(facts)
        return [(r, share) for r in RECIPES if r.key in wanted and (share := to_buy(
            r, wanted[r.key], minute, facts.side, self.ledger.bought(r.key, ticker)))]

    def pass_on(self):
        """Tell the newest decision. If that fails, every later look tries again while somebody could still act on it."""
        if not self.news:
            return
        limit, news = self.news
        if self.clock() > limit:
            # Paper's own purchases go on. Whoever follows them has to skip this minute.
            LOG.error("Nobody could be told what was decided for minute %s of %s", news["minute"], news["row"]["ticker"])
        else:
            try:
                self.tell(**news)
            except OSError:
                return
        self.news = None

    def buy(self, game, pair, facts, orders, late):
        """Fill every order from the book at arrival, or say why nobody can know what it would have bought."""
        problem = pair.arrival.why or ("fee_changed" if pair.arrival.fee != pair.signal.fee else None)
        # The reads above can wait on the disk, so the deadline applies to the moment of the purchase.
        if late or self.clock() > pair.at + DEADLINE:
            problem = "late"
        if problem:
            return missed(orders, facts, problem)
        return [attempt(r, share, game.row, facts, pair.at, self.ledger.cash[r.key], self.ledger.worth(r.key),
                        pair.signal, pair.arrival) for r, share in orders]

    def settle(self, now):
        for ticker in self.ledger.open_tickers():
            row = source.game(self.root, ticker)
            result, at = source.official(row) if row else (None, None)
            # Without a usable settlement time, the money counts from the moment the final result was seen.
            if result and parse_utc(row["close_time"]) <= (at or now) <= now:
                self.ledger.settle(ticker, result, at or now)
        if self.through:
            self.index.forget(int((self.through - HISTORY).timestamp()))
