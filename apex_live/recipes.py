"""The practice rule definitions are shared. Live orders always use real IOC fills."""

from dataclasses import replace
import math

from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, snap_price_to_grid
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.quiet import ORIGINAL, RECIPES as BASE
from kalshi_btc_lab.quiet_trials import TRIALS, EXECUTION_TRIALS
from kalshi_btc_lab.time_utils import parse_utc
from kalshi_btc_lab.walk_forward import _evaluate_spec_entry, _side_entry_audit

from .exchange import amount, check

ALL = {r.key: r for r in (*BASE, *TRIALS, *EXECUTION_TRIALS)}
SIMULATED = {"slow", "half"}
RECIPES = {k: r for k, r in ALL.items() if k not in SIMULATED}
BASE_KEYS = {r.key for r in BASE}


def describe(recipe):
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


def candidate(q, recipe, quantity, ranges=None):
    """Evaluate the original full-ladder signal, then price the chosen purchase size."""
    features = q.get("features")
    if not features:
        return None
    base = recipe.key in BASE_KEYS
    if base and not q.get("entry"):
        return None
    ranges = ranges or q.get("price_ranges") or DEFAULT_TAPERED_PRICE_RANGES
    book = OrderBookState.from_rest_payload(
        q["ticker"],
        {"orderbook_fp": {s + "_dollars": q["bids"][s] for s in ("yes", "no")}},
        received_at_utc=q["stamp"],
    )
    check(book.is_usable and not book.crossed_book and not book.invalid_levels_count)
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
