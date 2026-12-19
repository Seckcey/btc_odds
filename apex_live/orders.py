"""Pure order construction and liquidation checks. No exchange credentials."""

from datetime import timedelta
from decimal import Decimal as D
import uuid

from kalshi_btc_lab.economics import walk_book_to_sell
from kalshi_btc_lab.quiet import ORIGINAL
from kalshi_btc_lab.time_utils import parse_utc, utc_iso

from .exchange import MARKET, amount, check
from .recipes import RECIPES


def intent(ticker, outcome, count, limit, reason, close, now):
    """V2 always quotes YES, including the complement for a NO trade."""
    check(MARKET.fullmatch(ticker) and outcome in ("yes", "no"))
    check(0 < count <= ORIGINAL.contracts and count == count.quantize(D(".01")))
    check(0 < limit < 1 and limit == limit.quantize(D(".0001")))
    sell = reason != "buy"
    payload = {
        "ticker": ticker,
        "client_order_id": str(uuid.uuid4()),
        "side": "bid" if (outcome == "yes") != sell else "ask",
        "count": f"{count:.2f}",
        "price": f"{(limit if outcome == 'yes' else 1 - limit):.4f}",
        "time_in_force": "immediate_or_cancel",
        "reduce_only": sell,
        "self_trade_prevention_type": "taker_at_cross",
        "subaccount": 0,
    }
    return {
        "payload": payload,
        "outcome": outcome,
        "limit": str(limit),
        "reason": reason,
        "close": close,
        "at": utc_iso(now),
    }


def exit_plan(q, position, now, key="original"):
    recipe = RECIPES[key]
    if recipe.hold:
        return None
    spec = recipe.entry
    bids = [(amount(p), amount(n)) for p, n in q["bids"][position["side"]]]
    check(all(0 < p < 1 and n > 0 for p, n in bids))
    check(all(a[0] > b[0] for a, b in zip(bids, bids[1:])))
    remaining = amount(position["qty"])
    sale = walk_book_to_sell(bids, remaining)
    if not sale.fillable_qty:
        return None
    proceeds, cost = amount(position["proceeds"], signed=True), amount(position["cost"])
    net = (proceeds + sale.net_cash_usd - cost) / cost
    deadline = min(
        parse_utc(position["at"]) + timedelta(seconds=spec.max_hold_seconds),
        parse_utc(position["close"]) - timedelta(seconds=spec.close_buffer_seconds),
    )
    if position.get("exit_trigger") in ("loss", "time"):
        reason = position["exit_trigger"]
    elif spec.target_roi is not None and sale.fully_fillable and net >= spec.target_roi:
        reason = "target"
    elif spec.loss_stop_net_roi is not None and sale.fully_fillable and net <= spec.loss_stop_net_roi:
        reason = "loss"
    elif now >= deadline:
        reason = "time"
    else:
        return None
    return intent(q["ticker"], position["side"], remaining, sale.worst_fill_price, reason, q["close"], now)
