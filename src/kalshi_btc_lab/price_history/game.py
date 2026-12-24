"""Rebuilds one game from its recordings, message by message, as if it were happening now.

Every sample is taken at its own moment from what had arrived by then. So a later message cannot change an earlier sample.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from decimal import Decimal as D
import json
import sqlite3
from statistics import stdev
from typing import NamedTuple

from ..discovery.source import screen
from ..economics import ONE, to_decimal, walk_book_to_buy
from ..favorites.recipes import YES_ABOVE
from ..orderbook import OrderBookState
from . import recordings as tape
from .layout import GAMES, LENGTH, REACH, SAMPLES, SIZES, TIMES, TOO_OLD, VERSION, WINDOWS
from .recordings import SECOND, iso, micros, moment

STALE = TOO_OLD * SECOND
LATE, EARLY = 1_500_000, -250_000  # How long a message may take, and how far the two clocks may disagree. As in the practice readers.
ENOUGH = 50  # Of the 60 price changes in a minute.
NEVER = 1 << 62
BOTH = ("yes", "no")
BAD = (KeyError, TypeError, ValueError, AttributeError, ArithmeticError)


@dataclass
class Game:
    record: dict
    samples: list = field(default_factory=list)
    changes: list = field(default_factory=list)


class Quote(NamedTuple):
    """The offers at the end of one batch of messages."""
    received: int
    own: int
    yes: dict
    no: dict
    best: dict
    fee: D | None


def cents(price):
    return None if price is None else float(price * 100)


def seconds(micro):
    return None if micro is None else micro / SECOND


def record(opened, market=None, state="no_market"):
    """The row of a quarter hour, with everything unknown that nobody has worked out yet."""
    known = dict(open=iso(opened), close=iso(opened + LENGTH * SECOND), state=state, version=VERSION)
    if market:
        known |= dict(ticker=market["ticker"], strike_type=market["strike_type"])
    return {name: None for name, *_ in GAMES} | known


def readers(root, opened):
    """What the two practice readers say about their own coverage, by the same screen that Research uses."""
    if not all((root / group / "observations.sqlite3").is_file() for group in ("quiet", "trials")):
        return {}
    try:
        found = screen(root, moment(opened), 1)[0]
    except sqlite3.OperationalError:
        raise  # Busy. The worker asks again.
    except sqlite3.DatabaseError:
        return {}
    return dict(readers=json.dumps(found["stats"], separators=(",", ":")), readers_clean=int(not found["reasons"]),
                readers_reasons=json.dumps(found["reasons"], ensure_ascii=False, separators=(",", ":")))


def build(root, market, checkpoint=lambda: None, index=None):
    opened, closed = micros(market["open_time"]), micros(market["close_time"])
    if not tape.recorded(root, market["ticker"], opened, closed, "orderbook_ws"):
        return Game(record(opened, market, "no_recording") | readers(root, opened))
    return _Replay(root, market, opened, closed, checkpoint, index or tape.Index(root)).run()


class _Bitcoin:
    """The index during one game. A price that arrives after a newer one is no news and is left out."""

    def __init__(self, ticks, opened, closed, above):
        self.opened, self.closed, self.above = opened, closed, above
        self.ticks = []
        for tick in ticks:
            if not self.ticks or tick.own > self.ticks[-1].own:
                self.ticks.append(tick)
        self.received = [t.received for t in self.ticks]

    def known(self, at):
        count = bisect_right(self.received, at)
        while count and self.ticks[count - 1].own > at:
            count -= 1
        return self.ticks[:count]

    def sample(self, at, target):
        ticks = self.known(at)
        during = [t for t in ticks if t.own >= self.opened]
        row = dict(high=max((t.price for t in during), default=None), low=min((t.price for t in during), default=None))
        goal = None if target is None else float(target)
        if goal is not None and self.above is not None:
            row |= self._sides(ticks, during, at, goal)
        if not ticks or at - ticks[-1].own >= STALE:
            return row
        now = ticks[-1]
        row |= dict(price=now.price, price_at=iso(now.own), price_received_at=iso(now.received), price_age=seconds(at - now.own),
                    average_60s=now.average, average_60s_count=now.average_count)
        for window in WINDOWS:
            row[f"price_change_{window}s"] = self._change(ticks, now, window * SECOND)
        minute = [t for t in ticks if t.own >= now.own - 60 * SECOND]
        steps = [b.price - a.price for a, b in zip(minute, minute[1:]) if b.own - a.own == SECOND]
        if len(steps) >= ENOUGH:
            row["volatility_60s"] = stdev(steps)
        # At the opening the feed can still carry the average that decided the game before.
        if now.own > self.closed - 60 * SECOND:
            row |= dict(settle_average=now.settle, settle_count=now.settle_count)
        if goal is not None:
            gap = round(now.price - goal, 6)
            row |= dict(gap=gap, gap_abs=abs(gap), gap_percent=gap / goal * 100)
            if row.get("settle_average") is not None:
                row["settle_gap"] = round(row["settle_average"] - goal, 6)
        return row

    @staticmethod
    def _change(ticks, now, window):
        for tick in reversed(ticks):
            back = now.own - window - tick.own
            if back >= 0:
                return round(now.price - tick.price, 6) if back < STALE else None
        return None

    def _sides(self, ticks, during, at, goal):
        up = (lambda t: t.price > goal or self.above == "greater_or_equal" and t.price == goal)
        spent = {True: 0, False: 0}
        for tick, following in zip(ticks, [t.received for t in ticks[1:]] + [at]):
            spent[up(tick)] += max(0, min(following, tick.own + STALE, at) - max(tick.received, self.opened))
        return dict(seconds_up=seconds(spent[True]), seconds_down=seconds(spent[False]), crossings=sum(up(a) != up(b) for a, b in zip(during, during[1:])))


class _Replay:
    def __init__(self, root, market, opened, closed, checkpoint, index):
        self.root, self.market, self.ticker = root, market, market["ticker"]
        self.opened, self.closed, self.checkpoint = opened, closed, checkpoint
        span = root, self.ticker, opened, closed
        self.targets, bad_target = tape.targets(*span)
        self.trades, bad_trades = tape.trades(*span)
        ticks, bad_index = index.between(opened - tape.BEFORE, closed, checkpoint)
        self.damaged = bad_target or bad_trades or bad_index
        self.bitcoin = _Bitcoin(ticks, opened, closed, market["strike_type"] if market["strike_type"] in YES_ABOVE else None)
        self.arrivals = [t for t in self.trades or () if not t.block and t.received <= closed]
        self.arrived = 0
        self.last_trade = None
        # The order book
        self.book = OrderBookState(self.ticker)
        self.running = self.source = self.fee = self.quote = self.prices = self.last_frame = None
        self.best, self.dirty = dict.fromkeys(BOTH), set(BOTH)
        self.first_quote, self.last_quote, self.pause = None, opened, 0
        self.breaks = self.reconnects = self.late = self.updates = 0
        self.moved = []  # When a price changed.
        # What comes out
        self.samples, self.changes = [], []
        self.times = [opened + elapsed * SECOND for elapsed in TIMES]

    def run(self):
        try:
            for number, row in enumerate(tape.book(self.root, self.ticker, self.opened, self.closed)):
                if number % 5000 == 0:
                    self.checkpoint()
                at = micros(row.get("received_at_utc"))
                if at is not None and at > self.closed:
                    break
                if at is None or self.last_frame is not None and at < self.last_frame:
                    self.broke(self.last_frame or self.opened)
                    continue
                self.advance(at)
                self.last_frame = at
                self.updates += at >= self.opened
                try:
                    self.message(row, at)
                except BAD:
                    self.broke(at)
        except tape.DAMAGED:
            self.damaged = True
        self.advance(self.closed + 1)
        return Game(self.record(), self.samples, [(iso(at), *shown) for at, shown in self.changes])

    def advance(self, until):
        """Let everything happen that comes before this moment: a quote grows too old, a trade arrives, a sample is due."""
        while True:
            stale = self.quote.received + STALE if self.quote else NEVER
            trade = self.arrivals[self.arrived].received if self.arrived < len(self.arrivals) else NEVER
            sample = self.times[len(self.samples)] if len(self.samples) < len(self.times) else NEVER
            at = min(stale, trade, sample)
            if at >= until:
                return
            if at == stale:
                self.quote = None
                self.show(at)
            elif at == trade:
                arrived = self.arrivals[self.arrived]
                self.arrived += 1
                if self.last_trade is None or arrived.own >= self.last_trade.own:
                    self.last_trade = arrived
                    self.show(at)
            else:
                self.samples.append(self.sample(at))
                if not self.changes:
                    self.show(at)

    # The order book, with the same checks as the practice readers

    def message(self, row, at):
        data = row["ws_message"]
        msg, number = data["msg"], data["seq"]
        source = row["session_id"], data["sid"], row["l2_clear_gen"]
        if (msg["market_ticker"] != self.ticker or type(number) is not int or row.get("ticker_active") is not True or row.get("sid_seq_rejected")
                or row.get("batch_post_degraded") or row.get("eval_outcome") == "batch_interrupted"):
            return self.broke(at)
        if data["type"] == "orderbook_snapshot":
            if self.source is not None and source != self.source:
                self.reconnects += at >= self.opened
                self.withdraw(at)
            self.source = self.running = source
            self.fee = None
            self.book.apply_ws_snapshot(msg, seq=number, received_at_utc=row["received_at_utc"], envelope=data)
            self.dirty.update(BOTH)
        elif self.running is None:
            return None  # Nothing to change until the next full book.
        elif (source != self.running or data["type"] != "orderbook_delta" or number != self.book.last_seq + 1
              or not self.book.apply_ws_delta(msg, seq=number, received_at_utc=row["received_at_utc"], envelope=data)):
            return self.broke(at)
        else:
            self.dirty.add(msg["side"])
        if row.get("batch_eval_boundary") is True:
            self.batch_end(row, at)

    def batch_end(self, row, at):
        if "eval_fee_confirmed" in row:
            fee = to_decimal(row["eval_fee_multiplier"]) if row["eval_fee_confirmed"] is True else None
            self.fee = fee if fee is not None and 0 < fee <= 10 else None
        for side in self.dirty:
            self.best[side] = self.book.best_bid_level(side)
        self.dirty.clear()
        yes, no = self.best["yes"], self.best["no"]
        if not self.book.is_usable or not self.book.exchange_ts_ms or yes and no and yes[0] + no[0] > ONE:
            return
        own = self.book.exchange_ts_ms * 1000
        if not EARLY <= at - own <= LATE:
            self.late += at >= self.opened
            return
        prices = yes and yes[0], no and no[0]
        if at >= self.opened:
            self.pause = max(self.pause, at - self.last_quote)
            self.last_quote = at
            if self.first_quote is None:
                self.first_quote = at
            if self.prices is not None and prices != self.prices:
                self.moved.append(at)
        self.prices = prices
        self.quote = Quote(at, own, self.book.yes_bids.copy(), self.book.no_bids.copy(), dict(self.best), self.fee)
        self.show(at)

    def broke(self, at):
        if self.running is not None:
            self.breaks += at >= self.opened
        self.running = self.fee = None
        self.withdraw(at)

    def withdraw(self, at):
        if self.quote:
            self.quote = None
            self.show(at)

    # What comes out

    def shown(self):
        """Up's and Down's prices in cents. Buying one side is the same offer as selling the other."""
        if not self.quote:
            return "missing", None, None, None, None
        yes, no = (self.quote.best[side] and self.quote.best[side][0] for side in BOTH)
        state = "ok" if yes is not None and no is not None else "empty" if yes is None and no is None else "one_sided"
        return state, cents(None if no is None else ONE - no), cents(yes), cents(None if yes is None else ONE - yes), cents(no)

    def show(self, at):
        if at < self.opened:
            return
        row = *self.shown(), cents(self.last_trade.price) if self.last_trade else None
        if self.changes and self.changes[-1][0] == at:
            self.changes.pop()  # Several things in one instant. Only how it ends can be seen.
        if not self.changes or self.changes[-1][1] != row:
            self.changes.append((at, row))

    def sample(self, at):
        elapsed = (at - self.opened) // SECOND
        known = [pair for pair in self.targets if pair[0] <= at]
        arrived, target = known[-1] if known else (None, None)
        row = {name: None for name, *_ in SAMPLES}
        row |= dict(ticker=self.ticker, elapsed=elapsed, left=LENGTH - elapsed, at=iso(at), target=None if target is None else float(target),
                    target_received_at=iso(arrived), pause_so_far=seconds(max(self.pause, at - self.last_quote)), breaks_so_far=self.breaks,
                    reconnects_so_far=self.reconnects, late_so_far=self.late)
        row |= self.bitcoin.sample(at, target)
        row |= self.offers(at)
        if self.trades is not None:
            row |= self.trading(at)
        for window in WINDOWS:
            row[f"quote_changes_{window}s"] = len(self.moved) - bisect_right(self.moved, at - window * SECOND)
        return row

    def offers(self, at):
        state, up_buy, up_sell, down_buy, down_sell = self.shown()
        row = dict(quotes=state, up_buy=up_buy, up_sell=up_sell, down_buy=down_buy, down_sell=down_sell)
        if not self.quote:
            return row
        quote = self.quote
        row |= dict(quote_at=iso(quote.own), quote_received_at=iso(quote.received), quote_age=seconds(at - quote.received))
        yes, no = (quote.best[side] for side in BOTH)
        if yes and no:
            # Exact numbers first, so that no rounding error of the computer gets into the file.
            up = (ONE - no[0] + yes[0]) / 2
            row |= dict(spread=cents(ONE - no[0] - yes[0]), up_odds_quote=cents(up), down_odds_quote=cents(ONE - up))
        for side, other, best, own in (("up", quote.no, no, yes), ("down", quote.yes, yes, no)):
            if own:
                row[f"{side}_sell_size"] = float(own[1])
            if not best:
                continue
            row[f"{side}_buy_size"] = float(best[1])
            for reach in REACH:
                row[f"{side}_depth_{reach}c"] = float(sum(size for price, size in other.items() if price >= best[0] - D(reach) / 100))
            asks = [(ONE - price, size) for price, size in sorted(other.items(), reverse=True)]
            for size in SIZES:
                order = walk_book_to_buy(asks, size, multiplier=ONE if quote.fee is None else quote.fee)
                if order.fully_fillable:
                    row |= {f"{side}_fill_{size}": cents(order.vwap_price), f"{side}_slippage_{size}": cents(order.vwap_price - (ONE - best[0])),
                            f"{side}_fee_{size}": None if quote.fee is None else float(order.total_fee_usd)}
        return row

    def trading(self, at):
        row = {}
        if last := self.last_trade:
            row |= dict(last_trade=cents(last.price), last_trade_at=iso(last.own), up_odds_trade=cents(last.price), down_odds_trade=cents(ONE - last.price))
        for window in WINDOWS:
            recent = [t for t in self.arrivals[:self.arrived] if t.own > at - window * SECOND]
            row |= {f"trades_{window}s": len(recent), f"contracts_{window}s": float(sum(t.contracts for t in recent)),
                    f"up_contracts_{window}s": float(sum(t.contracts for t in recent if t.up is True)),
                    f"down_contracts_{window}s": float(sum(t.contracts for t in recent if t.up is False))}
        return row

    def record(self):
        pause = max(self.pause, self.closed - self.last_quote)
        state = "damaged" if self.damaged else "gaps" if self.breaks or pause >= STALE else "clean"
        found = record(self.opened, self.market, state)
        known = [pair for pair in self.targets if pair[0] <= self.closed]
        if known:
            found |= dict(target=float(known[-1][1]), target_known_at=iso(known[0][0]), target_known_after=seconds(known[0][0] - self.opened))
        if self.first_quote is not None:
            found["first_quote_after"] = seconds(self.first_quote - self.opened)
        arrivals = [at for at in self.bitcoin.received if self.opened <= at <= self.closed]
        edges = [self.opened, *arrivals, self.closed]
        found |= dict(longest_pause=seconds(pause), breaks=self.breaks, reconnects=self.reconnects, late_updates=self.late, updates=self.updates,
                      quote_changes=len(self.moved), index_updates=len(arrivals), longest_index_pause=seconds(max(b - a for a, b in zip(edges, edges[1:]))))
        if self.trades is not None:
            during = [t for t in self.trades if not t.block and t.own < self.closed]
            found |= dict(trades=len(during), contracts=float(sum(t.contracts for t in during)))
        return found | readers(self.root, self.opened)
