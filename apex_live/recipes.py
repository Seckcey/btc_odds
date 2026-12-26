"""Every recipe comes from the Paper app's own files, so both apps always have the same list. Live orders always use real IOC fills."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import math

from kalshi_btc_lab.economics import (
    DEFAULT_TAPERED_PRICE_RANGES, TAKER_COEFFICIENT, minimum_exit_grid_bid, net_buy_cost, snap_price_to_grid,
)
from kalshi_btc_lab.favorites.execution import affordable
from kalshi_btc_lab.favorites.recipes import BEFORE_CLOSE, DEADLINE, KEYS as FAVORITES, YES_ABOVE
from kalshi_btc_lab.favorites.source import is_game, strike_value
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.quiet import ORIGINAL, RECIPES as BASE
from kalshi_btc_lab.quiet_trials import TRIALS
from kalshi_btc_lab.time_utils import parse_utc
from kalshi_btc_lab.value.facts import Facts
from kalshi_btc_lab.value.recipes import KEYS as VALUE, MINUTES, STEP, ceiling, to_buy, wishes
from kalshi_btc_lab.value.report import seal
from kalshi_btc_lab.value.rules import RULES
from kalshi_btc_lab.value.words import SKIPS, percent, rule
from kalshi_btc_lab.walk_forward import _evaluate_spec_entry, _side_entry_audit

from .exchange import amount, check

QUIET = {r.key: r for r in (*BASE, *TRIALS)}
RECIPES = {**VALUE, **FAVORITES, **QUIET}
BASE_KEYS = {r.key for r in BASE}
# The lowest price at which each cheap leader buys. The rules of the others name none, or have it as `min_ask`.
CHEAPEST = {**dict.fromkeys(VALUE, D(".80")), "near_sure": D(".901"), "calm_leader": D(".901"), "seventies": D(".70")}
# Every other recipe waits for the result.
SELLS = {k: r.entry for k, r in QUIET.items() if not r.hold}


def describe(recipe):
    if recipe.key in VALUE:
        return rule(recipe.key)
    if recipe.key in FAVORITES:
        return (
            f"One look with 5 minutes left · Buys the side ahead if Bitcoin is at least ${recipe.gap} from the price to beat"
            f" · Up to {recipe.percent}% of its cash · Hold to result, no early sale"
        )
    spec = recipe.entry
    parts = [f"Minutes {int(spec.min_seconds_elapsed / 60)}–14", f"{spec.min_ask * 100:g}–{spec.max_ask * 100:g}¢"]
    if recipe.key in SELLS:
        parts += [f"+{percent(spec.target_roi)} goal", "No loss limit",
                  f"Sell after {int(spec.max_hold_seconds / 60)} min or with {spec.close_buffer_seconds:g}s left"]
    else:
        parts.append("Hold to result, no early sale")
    return " · ".join(parts)


def shares(key):
    """The smallest and the largest part of its money a recipe puts into one purchase, in percent.

    None for a recipe that always buys the same number of contracts.
    """
    if key in QUIET:
        return None
    if key in FAVORITES:
        return (D(FAVORITES[key].percent),) * 2
    r = VALUE[key]
    parts = [b - a for a, b in zip(r.steps, r.steps[1:]) if b - a >= STEP] or [r.share]
    return 100 * min(parts), 100 * r.share


def sizing(key, quantity):
    """How much a running slot buys."""
    if key in FAVORITES:
        return f"Up to {FAVORITES[key].percent}% of its cash, at most {quantity} contracts"
    if key not in VALUE:
        return f"{quantity} contracts per buy"
    r = VALUE[key]
    size = (f"Up to {percent(r.share)} of its money per round" if r.steps else
            f"{percent(r.share)} of its money each time" if r.buys > 1 else f"{percent(r.share)} of its money per round")
    times = f", in up to {r.buys} buys" if r.buys > 1 else ""
    return f"{size}{times}, at most {quantity} contracts per buy"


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


def dollars(value, up=False):
    """Whole cents. A price is rounded up and cash down, so the text never promises more than there is."""
    return f"${value.quantize(D('.01'), rounding=ROUND_CEILING if up else ROUND_FLOOR):,.2f}"


def shortfall(key, quantity, cash):
    """What a slot without a trade lacks when its cash can never buy its size. None while some price of the recipe fits.

    `fits` is the largest size that the cash buys at the highest asking price of the recipe. A purchase that needs
    several offers can cost a little more. Then the desk skips it and says so. A recipe that spends a share of the cash
    has no fixed size. There the largest share has to pay for one contract. `need` names the cash for that only where the
    rule has a lowest price. A five-minute recipe has none, so the desk reports its missed chances.
    """
    if key not in QUIET:
        need = least_cash(key)
        return None if cash >= need else dict(
            have=cash, need=need if key in VALUE else None, quantity=None, fits=0, share=shares(key)[1] / 100)
    low, high = (D(str(p)) for p in (QUIET[key].entry.min_ask, QUIET[key].entry.max_ask))
    need = most_it_can_cost(low, D(quantity))
    if cash >= need:
        return None
    fits = next((n for n in range(quantity, 0, -1) if most_it_can_cost(high, D(n)) <= cash), 0)
    return dict(have=cash, need=need, quantity=quantity, fits=fits)


def least_cash(key):
    """The least a slot needs to buy one contract with a recipe that spends a share of its cash, at the lowest price."""
    price = ceiling(CHEAPEST[key]) if key in VALUE else LEAST_PRICE
    return (100 * share_cost(price, 1) / shares(key)[1]).quantize(D(".0001"), rounding=ROUND_CEILING)


def share_cost(limit, quantity):
    """The most a purchase can cost, so a share of the cash is a real limit.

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
ODD = "Not a standard 15-minute round. Skipped this round."
POOR = "Not enough slot cash for one contract."
LEAST_PRICE = D(".001")
AGAIN = "Waiting for a fresh price."


def same_target(signal, market):
    """Kalshi's own record must still show the price to beat that chose the side."""
    strike = (signal.get("facts") or signal)["strike"]
    return strike_value(market.get("floor_strike")) == amount(strike) and market.get("strike_type") == signal["kind"]


def five_minute(q, recipe, now, since, cash, most, ranges=None):
    """Paper's rule on the latest real offers. Returns the order (side, limit, count), or None and the reason.

    `since` is when the slot was last ready to decide: started, back after a restart, or paid for its last trade.
    """
    if not is_game(dict(ticker=q["ticker"], open_time=q["open"], close_time=q["close"])):
        return None, ODD
    cutoff = parse_utc(q["close"]) - BEFORE_CLOSE
    if now <= cutoff:
        return None, "Waiting until five minutes are left."
    if since > cutoff:
        return None, "Not ready when five minutes were left. Waiting for the next round."
    signal = q.get("five")
    if not signal:
        if now > cutoff + DEADLINE:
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
    if now > cutoff + DEADLINE:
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
        return None, POOR if short else "Waiting for enough contracts for sale."
    grid = ranges or q.get("price_ranges") or DEFAULT_TAPERED_PRICE_RANGES
    if not all(snap_price_to_grid(price, grid) for price, _ in asks if price <= limit):
        return None, AGAIN
    return (side, limit, best), None


MINUTE = timedelta(minutes=1)
UNCHECKED = "This minute could not be checked. Skipped it."
NOTES = dict(
    first="Waiting for the first check, one minute into the round.",
    last="No more checks in this round.",
    checking="Checking the minute that just ended.",
    silent="Paper’s check did not arrive. Skipped this minute.",
    versions="Paper and Live run different versions. Update both. Nothing is bought until then.",
    nothing="The last check found nothing to buy for this recipe.",
    passed="The last check’s moment passed. Waiting for the next one.",
    unready="Not ready at the last check. Waiting for the next one.",
    used="This check is used. Waiting for the next one.",
    enough="Nothing to add this minute.",
    price="Nobody sells at this recipe’s price right now.",
)
SKIPPED = {code: f"{text}. Skipped this minute." for code, text in SKIPS.items()}
# The page shows these as they are.
PLAIN = {ODD, UNCHECKED, *NOTES.values(), *SKIPPED.values()}


def paper_says(told, q, at, now):
    """What Paper knew at the minute `at`, or None and the reason why nobody can buy on it.

    A decision counts only if nothing in it is damaged, it is about this minute of this round, was written by now, and says
    exactly what follows from its facts by the rules that both apps share.
    """
    try:
        if told["rules"] != RULES:
            return None, NOTES["versions"]
        if told["seal"] != seal(told):
            return None, UNCHECKED
        if told["reason"]:
            return None, SKIPPED.get(told["reason"], UNCHECKED)
        facts = Facts.load(told["facts"])
        above = facts.index - facts.strike
        if (
            told["ticker"] == q["ticker"]
            and [parse_utc(told[k]) for k in ("open", "close", "at")] == [parse_utc(q["open"]), parse_utc(q["close"]), at]
            and at <= parse_utc(told["told"]) <= now
            and facts.minute == told["minute"]
            and facts.lead == dict(yes=above, no=-above)[facts.side]
            and D(told["limit"]) == ceiling(facts.ask)
            and told["wants"] == {key: str(share) for key, share in wishes(facts).items()}
        ):
            return facts, None
    except (LookupError, TypeError, ValueError, ArithmeticError):
        pass
    return None, UNCHECKED


def cheap_leader(q, recipe, now, since, cash, worth, most, tried, bought, ranges=None):
    """Follow what Paper decided for the minute that just ended.

    The side, the highest price and the share of the money are always Paper's. This only finds out whether the slot may
    still follow, and how many whole contracts its own money buys at the highest price. `tried` is the last minute this
    slot sent an order for in this round, and `bought` holds its earlier purchases in it. Returns the order (side,
    limit, count, share), or None and the reason.
    """
    if not is_game(dict(ticker=q["ticker"], open_time=q["open"], close_time=q["close"])):
        return None, ODD
    opened = parse_utc(q["open"])
    minute = (now - opened) // MINUTE
    at, told = opened + minute * MINUTE, q.get("value")
    if minute not in MINUTES:
        return None, NOTES["first" if minute < MINUTES[0] else "last"]
    if not told or told["minute"] != minute:
        return None, NOTES["checking" if now <= at + DEADLINE else "silent"]
    facts, reason = paper_says(told, q, at, now)
    if not facts:
        return None, reason
    wanted = recipe.wants(facts)
    if not wanted:
        return None, NOTES["nothing"]
    if tried >= minute:
        return None, NOTES["used"]
    if since > at:
        return None, NOTES["unready"]
    if now > at + DEADLINE:
        return None, NOTES["passed"]
    side, limit = facts.side, ceiling(facts.ask)
    share = to_buy(recipe, wanted, minute, side, bought)
    if not share:
        return None, NOTES["enough"]
    asks = [price for price, _ in ladder(q).asks_ascending(side) if 0 < price <= limit]
    if not asks:
        return None, NOTES["price"]
    grid = ranges or q.get("price_ranges") or DEFAULT_TAPERED_PRICE_RANGES
    if not all(snap_price_to_grid(price, grid) for price in (limit, *asks)):
        return None, AGAIN
    budget = max(D(0), min(cash, worth * share)).quantize(D(".0001"), rounding=ROUND_FLOOR)
    count = min(affordable(limit, budget, D(1)), D(most))
    while count and share_cost(limit, count) > budget:
        count -= 1
    return ((side, limit, count, share), None) if count else (None, POOR)


def moment(q, key):
    """Where the signal of a recipe with a fixed moment stands in the quote, and until when its order may leave.

    A later order would be a different experiment. Paper counts it as a miss too.
    """
    if key in FAVORITES:
        return "five", parse_utc(q["close"]) - BEFORE_CLOSE + DEADLINE
    return "value", parse_utc(q["value"]["at"]) + DEADLINE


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
