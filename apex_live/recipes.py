"""The practice rule definitions are shared. Live orders always use real IOC fills."""

from dataclasses import replace
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import math

from kalshi_btc_lab.economics import (
    DEFAULT_TAPERED_PRICE_RANGES, TAKER_COEFFICIENT, minimum_exit_grid_bid, net_buy_cost, snap_price_to_grid,
)
from kalshi_btc_lab.favorites.execution import affordable
from kalshi_btc_lab.favorites.recipes import BEFORE_CLOSE, DEADLINE, RECIPES as FIVE_MINUTE, YES_ABOVE, Recipe as FiveMinute
from kalshi_btc_lab.favorites.source import is_game, strike_value
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.quiet import ORIGINAL, RECIPES as BASE
from kalshi_btc_lab.quiet_trials import TRIALS, EXECUTION_TRIALS
from kalshi_btc_lab.time_utils import parse_utc
from kalshi_btc_lab.walk_forward import _evaluate_spec_entry, _side_entry_audit

from .exchange import amount, check


class Favorite(FiveMinute):
    """Paper's five-minute rule: one look with five minutes left, then hold to the result."""

    hold = True


QUIET = {r.key: r for r in (*BASE, *TRIALS, *EXECUTION_TRIALS)}
FAVORITES = {r.key: Favorite(r.gap, r.percent) for r in FIVE_MINUTE}
ALL = {**FAVORITES, **QUIET}
SIMULATED = {"slow", "half"}
RECIPES = {k: r for k, r in ALL.items() if k not in SIMULATED}
BASE_KEYS = {r.key for r in BASE}


def describe(recipe):
    if recipe.key in FAVORITES:
        return (
            f"One look with 5 minutes left · Buys the side ahead if Bitcoin is at least ${recipe.gap} from the price to beat"
            f" · Up to {recipe.percent}% of its cash · Hold to result, no early sale"
        )
    spec = recipe.entry
    start = int(spec.min_seconds_elapsed / 60)
    parts = [f"Minutes {start}–14", f"{spec.min_ask * 100:g}–{spec.max_ask * 100:g}¢"]
    if recipe.hold:
        parts.append("Hold to result, no early sale")
    else:
        if spec.target_roi is not None:
            parts.append(f"+{int(spec.target_roi * 100)}% goal")
        parts.append(
            f"−{int(-spec.loss_stop_net_roi * 100)}% loss trigger"
            if spec.loss_stop_net_roi is not None
            else "No loss limit"
        )
        if spec.close_buffer_seconds:
            parts.append(f"Sell after {int(spec.max_hold_seconds / 60)} min or with 15s left")
        else:
            parts.append("Otherwise hold to result")
    if recipe.key in SIMULATED:
        parts.append("Practice only. Simulated liquidity or delay.")
    elif recipe.key.startswith("exec_"):
        parts.append("Live uses actual account checks and exchange timing")
    return " · ".join(parts)


def ladder(q):
    book = OrderBookState.from_rest_payload(
        q["ticker"],
        {"orderbook_fp": {s + "_dollars": q["bids"][s] for s in ("yes", "no")}},
        received_at_utc=q["stamp"],
    )
    check(book.is_usable and not book.crossed_book and not book.invalid_levels_count)
    return book


def most_it_can_cost(limit, quantity):
    # At most 100 sub-fills per whole contract at 0.01 quantity precision.
    # Allow one microdollar each plus a cent of balance alignment.
    return net_buy_cost(limit, quantity) + D(".01") + quantity * D(".0001")


def share_cost(limit, quantity):
    """The most a five-minute purchase can cost, so its share of the cash is a real limit.

    Every hundredth of a contract can be its own fill. Each can round up a microdollar of fee and a ten-thousandth of
    a dollar of balance, and a fill this small gets none of it back. That is how Kalshi rounds an account opened
    directly with it, the only kind this app supports: https://docs.kalshi.com/getting_started/fee_rounding
    """
    each = limit + TAKER_COEFFICIENT * limit * (1 - limit) + 100 * (D(".000001") + D(".0001"))
    return (quantity * each).quantize(D(".0001"), rounding=ROUND_CEILING)


UNKNOWN = {
    "brti": "No fresh Bitcoin price at five minutes left. Skipped this round.",
    "strike": "The price to beat was not known at five minutes left. Skipped this round.",
}


LATE = "The five-minute moment passed. Waiting for the next round."


def deadline(q):
    """A later order would be a different experiment. Paper counts it as a miss too."""
    return parse_utc(q["close"]) - BEFORE_CLOSE + DEADLINE


def same_target(signal, market):
    """Kalshi's own record must still show the price to beat that chose the side."""
    return strike_value(market.get("floor_strike")) == amount(signal["strike"]) and market.get("strike_type") == signal["kind"]


def five_minute(q, recipe, now, since, cash, most, ranges=None):
    """Paper's rule on the latest real offers. Returns the order (side, limit, count), or None and the reason.

    `since` is when the slot was last ready to decide: started, back after a restart, or paid for its last trade.
    """
    if not is_game(dict(ticker=q["ticker"], open_time=q["open"], close_time=q["close"])):
        return None, "Not a standard 15-minute round. Skipped this round."
    cutoff = parse_utc(q["close"]) - BEFORE_CLOSE
    if now <= cutoff:
        return None, "Waiting until five minutes are left."
    if since > cutoff:
        return None, "Not ready when five minutes were left. Waiting for the next round."
    signal = q.get("five")
    if not signal:
        if now > deadline(q):
            return None, "No Bitcoin reading was ready with five minutes left. Skipped this round."
        return None, "Checking Bitcoin with five minutes left."
    check(parse_utc(signal["cutoff"]) == cutoff)
    if signal.get("reason"):
        return None, UNKNOWN[signal["reason"]]
    # The side and the distance always come from the two prices, so they cannot disagree.
    price, strike = amount(signal["price"]), amount(signal["strike"])
    check(signal["kind"] in YES_ABOVE and price > 0 and strike > 0)
    ahead = price - strike
    if abs(ahead) < recipe.gap:
        return None, "Bitcoin was too close to the price to beat. Skipped this round."
    if now > deadline(q):
        return None, LATE
    side = "yes" if ahead > 0 else "no"
    budget = (max(D(0), cash) * recipe.percent / 100).quantize(D(".0001"), rounding=ROUND_FLOOR)
    asks = [(price, size) for price, size in ladder(q).asks_ascending(side) if 0 < price < 1]
    best, limit, depth = D(0), None, D(0)
    for price, size in asks:
        depth += size
        count = min(affordable(price, budget, D(1)), depth.to_integral_value(rounding=ROUND_FLOOR), D(most))
        while count and share_cost(price, count) > budget:
            count -= 1
        if count > best:
            best, limit = count, price
    if not best:
        short = asks and share_cost(asks[0][0], D(1)) > budget
        return None, "Not enough slot cash for one contract." if short else "Waiting for enough contracts for sale."
    grid = ranges or q.get("price_ranges") or DEFAULT_TAPERED_PRICE_RANGES
    if not all(snap_price_to_grid(price, grid) for price, _ in asks if price <= limit):
        return None, "Waiting for a fresh price."
    return (side, limit, best), None


def candidate(q, recipe, quantity, ranges=None):
    """Evaluate the original full-ladder signal, then price the chosen purchase size."""
    features = q.get("features")
    if not features:
        return None
    base = recipe.key in BASE_KEYS
    if base and not q.get("entry"):
        return None
    ranges = ranges or q.get("price_ranges") or DEFAULT_TAPERED_PRICE_RANGES
    book = ladder(q)
    row = dict(features)
    check(all(type(v) in (int, float) and math.isfinite(v) for v in row.values()))
    ts = parse_utc(q["stamp"])
    row.update(
        sec_elapsed=(ts - parse_utc(q["open"])).total_seconds(),
        sec_to_close=(parse_utc(q["close"]) - ts).total_seconds(),
    )
    spec = recipe.entry
    screen = spec if base else replace(spec, target_roi=None, contracts=ORIGINAL.contracts)
    for side in ("yes", "no"):
        row[side] = _side_entry_audit(book, side, ORIGINAL.contracts, ranges, require_3pct_interior_bid=base)
    chosen = _evaluate_spec_entry(screen, row)
    if not chosen:
        return None
    side, limit, audit = chosen
    if base and (q["entry"]["side"] != side or amount(q["entry"]["limit"]) != limit):
        return None
    if quantity != ORIGINAL.contracts:
        audit = _side_entry_audit(book, side, quantity, ranges, require_3pct_interior_bid=False)
        if not audit["eligible"]:
            return None
        limit = audit["worst_fill_ask"]
    if (
        spec.target_roi is not None
        and minimum_exit_grid_bid(
            audit["committed_c"], quantity, target_roi=spec.target_roi, price_ranges=ranges
        )
        is None
    ):
        return None
    if not snap_price_to_grid(limit, ranges):
        return None
    return side, limit
