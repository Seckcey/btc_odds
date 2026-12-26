"""One decision path for both experiments. The practice reader rebuilds the book and the practice broker fills it."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal as D, InvalidOperation, ROUND_FLOOR

from ..discovery.source import records
from ..economics import ONE, TAKER_COEFFICIENT, ZERO, PositionEpisodeLedger, net_buy_cost
from ..orderbook import OrderBookState
from ..paper_broker import PaperBroker
from ..quiet_worker import Round
from ..time_utils import parse_utc, utc_iso
from .recipes import (BEFORE_CLOSE, BOOK_CLOCK_SKEW, CUSHION, DEADLINE, LATENCY_MS, MAX_BOOK_DELAY, RECIPES,
                      TIMEOUT_MS, VISIBLE, YES_ABOVE)

FRAME_ERRORS = (ValueError, KeyError, TypeError, AttributeError, InvalidOperation, OverflowError)
UNPROVEN = "book_unconfirmed"


@dataclass(frozen=True)
class View:
    """The standing book at one instant, and the reason it cannot be trusted, if any."""
    book: OrderBookState
    fee: D | None
    why: str | None


class NoQuotes:
    """These recipes use no quote history, so skip the practice reader's rolling features."""

    def __init__(self):
        self.mids = {}

    def observe(self, book, ts):
        pass

    def remember_highs(self, book):
        pass

    def entry_row(self, *args):
        return None


class Watch(Round):
    """The practice reader's continuity checks, keeping only the books at the cutoff and at order arrival.

    A quiet book and a dead feed look the same at the instant itself. Each kept book therefore stays unproven until
    the very next frame arrives in time on the same connection with the next sequence number. That frame shows that
    no update was lost. Its prices are never used, and without it the order is a miss.
    """

    def __init__(self, market):
        super().__init__(market, [])
        self.quotes = NoQuotes()
        self.cutoff = self.close - BEFORE_CLOSE
        self.due = self.cutoff + timedelta(milliseconds=LATENCY_MS)
        self.limit = self.cutoff + DEADLINE
        self.signal = self.arrival = None
        # Kept books that still need their next frame, and anything that broke while the order was on its way.
        self.waiting, self.trouble = [], None
        self.expired = False

    @property
    def done(self):
        kept = [v for v in (self.signal, self.arrival) if v]
        return self.expired or not self.waiting and (len(kept) == 2 or any(v.why for v in kept))

    @property
    def prompt(self):
        """The latest frame reached the collector soon after the exchange sent it, as the practice reader requires."""
        sent, received = self.book.exchange_ts_ms, parse_utc(self.book.local_received_at_utc)
        return bool(sent and received) and -BOOK_CLOCK_SKEW <= received.timestamp() - sent / 1000 <= MAX_BOOK_DELAY

    def problem(self):
        if self.connection is None:
            return "book_gap"
        if not self.book.is_usable or self.book.crossed_book:
            return "book_invalid"
        if not self.prompt:
            return "book_stale"
        if not self.fee or not self.fee.is_finite() or not 0 < self.fee <= 10:
            return "fee_unconfirmed"
        return None

    def keep(self, name, why=None):
        why = why or self.problem()
        if not why:
            self.waiting.append(name)
        setattr(self, name, View(self.book.immutable_copy(), self.fee, why or UNPROVEN))

    def capture(self, through):
        """Freeze each book once the timeline has passed its instant. Nothing later can replace it."""
        if self.signal is None and through > self.cutoff:
            self.keep("signal")
        if self.arrival is None and through > self.due:
            self.keep("arrival", self.trouble)

    def judge(self, why, ts=None):
        """Apply what the next frame showed to every book that was waiting for it."""
        for name in self.waiting:
            # A frame from before the instant that reaches the disk this late was missing from the kept book.
            early = ts and ts <= (self.cutoff if name == "signal" else self.due)
            setattr(self, name, replace(getattr(self, name), why="late" if early else why))
        self.waiting.clear()

    def spoil(self, why):
        """A break between the cutoff and arrival cancels the order, even if a new book follows in time."""
        if self.signal and self.arrival is None:
            self.trouble = self.trouble or why

    def gap(self, at=None):
        super().gap(at)
        self.judge("book_gap")
        self.spoil("book_gap")

    def consume(self, rec, now):
        ts = parse_utc(rec["received_at_utc"])
        if ts and ts <= now:
            self.capture(ts)
            # Live decisions end here, so a later frame proves nothing in a replay either.
            self.expired = self.expired or ts > self.limit
        if self.done:
            return None
        connection, seq = self.connection, self.book.last_seq
        super().consume(rec, now)
        if self.connection is None:
            return None
        if connection != self.connection:
            broken = "book_gap"
        else:
            broken = None if self.book.last_seq == seq + 1 else UNPROVEN
        self.judge(broken or (None if self.prompt else "book_stale"), ts)
        if broken:
            self.spoil(broken)
        elif self.signal and rec.get("batch_eval_boundary") is True and self.fee != self.signal.fee:
            self.spoil("fee_changed" if self.fee else "fee_unconfirmed")
        return None

    def caught_up(self, now):
        self.capture(now - VISIBLE)


def replay(root, market, checkpoint):
    """Read a sealed book in receipt order and stop as soon as both kept books are proven or one has failed."""
    watch = Watch(market)
    for i, rec in enumerate(records(root, market), 1):
        if i % 4096 == 0:
            checkpoint()
        ts = None
        try:
            ts = parse_utc(rec["received_at_utc"])
            watch.consume(rec, ts)
        except FRAME_ERRORS:
            watch.gap(ts)
        if watch.done:
            break
    watch.capture(watch.close)
    return watch


def affordable(price, budget, fee):
    """Whole contracts the budget can pay for if every one of them fills at this price, fees included."""
    each = price + TAKER_COEFFICIENT * fee * price * (ONE - price)
    count = max(ZERO, ((budget - CUSHION) / each).to_integral_value(rounding=ROUND_FLOOR))
    while count and net_buy_cost(price, count, multiplier=fee) + CUSHION > budget:
        count -= 1
    return count


def order_for(asks, budget, fee):
    """The largest displayed purchase the budget covers even at its limit price, at the lowest such limit."""
    offers = [(price, size) for price, size in asks if ZERO < price < ONE]
    if offers and not affordable(offers[0][0], budget, fee):
        return None, "budget_too_small"
    best, limit, depth = ZERO, None, ZERO
    for price, size in offers:
        depth += size
        count = min(affordable(price, budget, fee), depth.to_integral_value(rounding=ROUND_FLOOR))
        if count > best:
            best, limit = count, price
    return ((best, limit), None) if best else (None, "no_offers")


def fill(key, market, side, at, budget, count, limit, fee, arrival):
    """Send one immediate-or-cancel order and fill it from the book at arrival."""
    # The broker holds this budget and nothing else, so its own cash checks make overspending impossible.
    broker = PaperBroker(experiment_id=key, initial_cash_usd=budget, execution_latency_ms=LATENCY_MS,
                         order_timeout_ms=TIMEOUT_MS, fee_multiplier=fee, target_roi=None, persist_to_store=False)
    name = f"{key}:{market['ticker']}"
    sent = broker.submit_order_intent(
        intent_id=name, episode_id=name, ticker=market["ticker"], side=side, side_action="buy", quantity=count,
        submitted_at_utc=utc_iso(at), reason=key, limit_price=limit, time_in_force="ioc",
        market_close_utc=market["close_time"])
    broker.on_book_arrival(arrival.book, sent.arrival_due_utc)
    held = broker.episodes[name]
    entry = dict(state="missed", limit_price=str(limit), requested=str(count))
    if not held.total_bought_qty:
        return dict(entry, reason="no_fill")
    if broker.has_active_orders or held.committed_cash_usd > budget:
        raise ArithmeticError("Unreconciled paper order")
    return dict(entry, state="open", quantity=str(held.total_bought_qty), cost=str(held.committed_cash_usd),
                fees=str(held.total_fees_usd), fills=sent.fills)


def attempt(recipe, market, side, cutoff, cash, signal, arrival):
    """Spend one recipe's share of its cash at the cutoff."""
    budget = (cash * recipe.percent / 100).quantize(D(".0001"), rounding=ROUND_FLOOR)
    entry = dict(recipe=recipe.key, state="missed", side=side, budget=str(budget))
    order, reason = order_for(signal.book.asks_ascending(side), budget, signal.fee)
    if reason:
        return dict(entry, reason=reason)
    return {**entry, **fill(recipe.key, market, side, cutoff, budget, *order, signal.fee, arrival)}


def payout(entry, result):
    """Pay a held position with the shared settlement accounting."""
    held = PositionEpisodeLedger(
        episode_id=entry["recipe"], ticker=entry["ticker"], side=entry["side"], target_roi=None,
        committed_cash_usd=D(entry["cost"]), open_quantity=D(entry["quantity"]), total_bought_qty=D(entry["quantity"]))
    return held.record_settlement(result == "yes")


def play(ledger, market, tick, strike, evidence, now):
    """Judge one game for all recipes and save the whole outcome at once.

    `evidence` returns the cutoff view, the arrival view and an overriding problem. It runs only when a recipe
    qualifies, so most history needs no book replay.
    """
    reason = ("strike_type" if market["strike_type"] not in YES_ABOVE else "brti" if tick is None
              else "strike" if strike is None else None)
    if reason:
        ledger.record(market, "excluded", now, reason=reason)
        return
    gap = tick.price - strike
    side = "yes" if gap > 0 else "no" if gap < 0 else None
    signal = dict(side=side, price=str(tick.price), strike=str(strike), gap=str(gap),
                  tick_ms=tick.source_ms, tick_received=utc_iso(tick.received))
    chosen = [r for r in RECIPES if abs(gap) >= r.gap]
    if not chosen:
        ledger.record(market, "evaluated", now, signal=signal)
        return
    first, second, problem = evidence()
    if not problem:
        problem = first.why or second.why or ("fee_changed" if first.fee != second.fee else None)
    if problem:
        entries = [dict(recipe=r.key, state="missed", side=side, reason=problem) for r in chosen]
        ledger.record(market, "unpriced", now, reason=problem, signal=signal, entries=entries)
        return
    cutoff = parse_utc(market["close_time"]) - BEFORE_CLOSE
    entries = [attempt(r, market, side, cutoff, ledger.cash[r.key], first, second) for r in chosen]
    ledger.record(market, "evaluated", now, signal=signal, entries=entries)
