"""Matched practice buys on the same saved signal. No broker, cash account or order API."""

from collections import Counter
from heapq import merge
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D

from .economics import OrderFeeAccumulator
from .maker_tape import TapeUnavailable, observe
from .quiet_trials import TRIALS
from .time_utils import parse_utc, utc_iso

# Each pair is independent. Never add these observations to practice account balances.
SIZES = {"settle": 7, "lower_settle": 3}
RECIPES = {trial.experiment_id: trial for trial in TRIALS if trial.key in SIZES}
DELAY = timedelta(milliseconds=250)
WINDOW = timedelta(seconds=10)
CUTOFF = timedelta(minutes=1)


@dataclass
class Purchase:
    qty: D = D(0)
    gross: D = D(0)
    fee: D = D(0)

    def fill(self, price, qty, fees, *, taker):
        charge = fees.apply_fill(side_action="buy", price=price, contracts=qty, is_taker=taker)
        self.qty += qty
        self.gross += price * qty
        self.fee += charge.net_fee

    def recorded(self):
        return dict(qty=str(self.qty), gross=str(self.gross), fee=str(self.fee), net=None)


def buy_now(book, side, size, limit):
    """One chance against visible offers on arrival, never beyond the size-specific limit."""
    result, fees = Purchase(), OrderFeeAccumulator()
    for price, volume in book.asks_ascending(side):
        if price > limit or result.qty >= size:
            break
        if volume > 0:
            result.fill(price, min(volume, size - result.qty), fees, taker=True)
    return result


def buy_wait(book, side, size, price, trades, arrival, deadline, changes=(), *, queue="visible"):
    """Post only on arrival. Model the queue and opposing volume once resting."""
    result, fees = Purchase(), OrderFeeAccumulator()
    asks = book.asks_ascending(side)
    if asks and asks[0][0] <= price:
        return result, "The offer would have bought immediately, so the waiting order was rejected."
    ahead = dict(book.bids_descending(side)).get(price, D(0))
    if queue == "front":
        ahead = D(0)
    initial = ahead
    opposite = "no" if side == "yes" else "yes"
    # Process prints before displayed depth updates at the same exchange
    # millisecond. Never subtract a trade twice, or move a new buyer ahead.
    sales = ((t, 0, (yes if side == "yes" else 1 - yes), n)
             for t, taker, yes, n in trades if taker == opposite and n > 0)
    quotes = ((t, 1, depth, (ask, n)) for t, depth, ask, n in changes)
    executed = D(0)
    cross = False
    for stamp, quote, value, detail in merge(sales, quotes, key=lambda e: (e[0], e[1])):
        if not arrival < stamp <= deadline:
            continue
        if quote:
            if queue != "keep":
                ahead = min(ahead, value)
            ask, available = detail
            if ask is None or ask > price or available <= result.qty:
                continue
            # A seller resting at/below our bid after arrival would meet
            # our order. Use a lower bound, never add the same visible
            # seller repeatedly or add a print to possibly overlapping depth.
            ahead = D(0)
            target = available
            cross = True
        else:
            if value > price:
                continue
            if value < price:
                ahead = D(0)
            consumed = min(ahead, detail)
            ahead -= consumed
            executed += detail - consumed
            target = executed
        qty = min(size, target) - result.qty
        if qty > 0:
            result.fill(price, qty, fees, taker=False)
        if result.qty == size:
            break
    note = f"Offered {price * 100:g}¢ with {initial:g} contracts ahead in line."
    if cross:
        note += " A seller reached our offer after it was resting. The fill is estimated."
    if not result.qty:
        note += " No purchase before the wait ended."
    elif result.qty < size:
        note += " Some contracts filled. The rest expired."
    return result, note


def compare(root, signal):
    start = parse_utc(signal["at"])
    opened = parse_utc(signal["opened"])
    close = parse_utc(signal["close"])
    arrival = start + DELAY
    deadline = min(start + WINDOW, close - CUTOFF)
    if arrival >= deadline:
        raise TapeUnavailable("Too little time before the last minute.")
    size, side = D(SIZES[signal["key"]]), signal["side"]
    before, standing, trades, changes = observe(root, signal["ticker"], opened, start, arrival,
                                               deadline, queue_side=side)
    original_limit = D(signal["limit_price"])
    if side not in ("yes", "no") or not 0 < original_limit < 1 or not before.best_bid_level(side):
        raise TapeUnavailable("Missing original price or direction.")
    # Retain the recipe's original ceiling, even when a smaller order
    # would have received a better initial price. Slippage up to it counts.
    offered = sum((n for p, n in before.asks_ascending(side) if p <= original_limit), D(0))
    if offered < size:
        raise TapeUnavailable("The recorded prices do not confirm the original signal.")
    immediate = buy_now(standing, side, size, original_limit)
    bid = before.best_bid_level(side)[0]
    if not 0 < bid <= original_limit:
        raise TapeUnavailable("Invalid bid for this signal.")
    waiting, reason = buy_wait(standing, side, size, bid, trades, arrival, deadline, changes)
    # Compare on the same complete evidence; never score the short wait on a
    # different set of signals just because the longer tape was unavailable.
    scenarios = {}
    for seconds in (3, 10) if deadline >= start + WINDOW else ():
        until = min(deadline, start + timedelta(seconds=seconds))
        for queue in ("front", "visible", "keep"):
            entry, _ = buy_wait(standing, side, size, bid, trades, arrival, until, changes, queue=queue)
            scenarios[f"{seconds}_{queue}"] = entry.recorded()
    if deadline < start + WINDOW:
        reason += " The wait ended early before the final minute."
    return dict(now=immediate.recorded(), wait=waiting.recorded(), reason=reason, scenarios=scenarios,
                arrival=utc_iso(arrival), deadline=utc_iso(deadline), bid=str(bid), limit=str(original_limit))


def settled(pair, side, winner):
    if winner not in ("yes", "no") or side not in ("yes", "no"):
        raise ValueError("Missing round outcome")
    for entry in (pair["now"], pair["wait"], *pair.get("scenarios", {}).values()):
        payout = D(entry["qty"]) if winner == side else D(0)
        entry["net"] = str(payout - D(entry["gross"]) - D(entry["fee"]))
    return pair


def summary(records, *, scenarios=True):
    done = [r for r in records if r["state"] == "settled"]
    excluded = sum(r["state"] == "excluded" for r in records)
    result = dict(signals=len(records), compared=len(done), excluded=excluded,
                  pending=len(records) - len(done) - excluded,
                  missed_wins=0, avoided_losses=0)
    result["exclusions"] = dict(Counter(r.get("reason") or "Unknown" for r in records
                                        if r["state"] == "excluded"))
    result["rounds"] = len({r["ticker"] for r in done})
    for key in ("now", "wait"):
        result[key] = dict(
            net=str(sum((D(r[key]["net"]) for r in done), D(0))),
            fees=str(sum((D(r[key]["fee"]) for r in done), D(0))),
            filled=sum(D(r[key]["qty"]) > 0 for r in done),
            partial=sum(0 < D(r[key]["qty"]) < SIZES[r["key"]] for r in done),
            wins=sum(D(r[key]["net"]) > 0 for r in done),
        )
    for pair in done:
        if not D(pair["wait"]["qty"]):
            baseline = D(pair["now"]["net"])
            result["missed_wins"] += baseline > 0
            result["avoided_losses"] += baseline < 0
    result["delta"] = str(D(result["wait"]["net"]) - D(result["now"]["net"]))
    result["mean"] = str(D(result["delta"]) / len(done)) if done else None
    if scenarios:
        # An older worker can settle the original pair during rollback without
        # settling the extra estimates. Do not mix those records into any arm.
        required = [f"{s}_{q}" for s in (3, 10) for q in ("front", "visible", "keep")]
        matched = [p for p in done if p.get("scenarios") and
                   all(p["scenarios"].get(k, {}).get("net") is not None for k in required)
                   and parse_utc(p["deadline"]) >= parse_utc(p["at"]) + WINDOW]
        result["sensitivity"] = {}
        for seconds in (3, 10):
            for queue in ("front", "visible", "keep"):
                key = f"{seconds}_{queue}"
                pairs = [dict(p, wait=p["scenarios"][key]) for p in matched]
                result["sensitivity"][key] = summary(pairs, scenarios=False)
    return result


def report(records, *, started, now, ticker, state):
    rows = []
    for r in RECIPES.values():
        matching = [p for p in records if p["key"] == r.key]
        last = max(matching, key=lambda p: p["at"], default=None)
        rows.append(dict(key=r.key, name=r.name, quantity=SIZES[r.key], **summary(matching),
                         latest={k: last.get(k) for k in ("ticker", "side", "at", "state", "now", "wait", "reason")}
                         if last else None))
    return dict(mode="practice", as_of=utc_iso(now), ticker=ticker, started=started, state=state,
                rows=rows, totals=summary(records))
