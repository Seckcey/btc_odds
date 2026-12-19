"""Independent, forward-only Quiet Theta practice accounts. No exchange client."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any

from .economics import ZERO, net_buy_cost
from .features import compute_1s_resampled_quote_dynamics
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import OperationalStore, normalized_terminal_market_result
from .time_utils import parse_utc, utc_iso
from .walk_forward import (
    EXP_ALL_WINDOW_SUBPENNY,
    REGISTERED_WALK_FORWARD_POLICIES,
    WalkForwardPolicySpec,
    _evaluate_spec_entry,
    _side_entry_audit,
)

ORIGINAL = next(p for p in REGISTERED_WALK_FORWARD_POLICIES if p.policy_id == EXP_ALL_WINDOW_SUBPENNY)
LATE = replace(ORIGINAL, min_seconds_elapsed=480.0)
LATENCY_MS = 250
TIMEOUT_MS = 4500


@dataclass(frozen=True)
class Recipe:
    key: str
    name: str
    entry: WalkForwardPolicySpec
    hold: bool = False
    start: Decimal = Decimal("2000")

    @property
    def digest(self) -> str:
        spec = asdict(self)
        del spec["name"], spec["entry"]["label"]
        raw = json.dumps([spec, LATENCY_MS, TIMEOUT_MS, "ws-v1"], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    @property
    def experiment_id(self) -> str:
        return f"quiet_{self.key}_{self.digest}"


# The hold pairs use exactly the same entry screens, including target reachability.
RECIPES = (
    Recipe("original", "Quiet market · Original", ORIGINAL),
    Recipe("later", "Quiet market · Start later", LATE),
    Recipe("hold", "Quiet market · Wait for the result", ORIGINAL, True),
    Recipe("later_hold", "Quiet market · Start later and wait", LATE, True),
    Recipe("hundred", "Original · $100 practice account", ORIGINAL, start=Decimal("100")),
)


class Quotes:
    """Incremental equivalent of the walk-forward quote features, shared read-only by all accounts."""

    def __init__(self) -> None:
        self.mids: dict[int, tuple[datetime, float]] = {}
        self.peaks = {"yes": 0.0, "no": 0.0}

    def remember_highs(self, book: OrderBookState):
        top = {side: book.best_bid_level(side) for side in self.peaks}
        for side, level in top.items():
            if level:
                self.peaks[side] = max(self.peaks[side], float(level[0]))
        return top

    def observe(self, book: OrderBookState, now: datetime) -> None:
        top = self.remember_highs(book)
        if top["yes"] and top["no"]:
            mid = float((top["yes"][0] + 1 - top["no"][0]) / 2)
            self.mids[int(now.timestamp())] = (now, mid)
        cutoff = now - timedelta(seconds=60)
        while self.mids and self.mids[next(iter(self.mids))][0] < cutoff:
            self.mids.pop(next(iter(self.mids)))

    def entry_row(self, book: OrderBookState, now: datetime, market: dict, fee: Decimal) -> dict | None:
        y, n = book.best_bid_level("yes"), book.best_bid_level("no")
        if not y or not n or len(self.mids) < ORIGINAL.min_usable_books_60s:
            return None
        elapsed = round((now - parse_utc(market["open_time"])).total_seconds(), 3)
        left = round((parse_utc(market["close_time"]) - now).total_seconds(), 3)
        if elapsed < ORIGINAL.min_seconds_elapsed or left < ORIGINAL.min_seconds_to_close:
            return None
        dyn = compute_1s_resampled_quote_dynamics(
            resampled_60={k: v for k, (_, v) in self.mids.items()},
            resampled_30={k: v for k, (t, v) in self.mids.items() if (now - t).total_seconds() <= 30},
            mid_now=float((y[0] + 1 - n[0]) / 2),
        )
        row = dict(
            sec_elapsed=elapsed, sec_to_close=left, usable_books_60s=dyn["usable_books_60s"],
            delta_30_yes=round(dyn["quote_mid_delta_30s"], 6), vol_60=round(dyn["quote_mid_vol_60s"], 6),
        )
        for side, other in (("yes", n), ("no", y)):
            row[f"max_{side}_bid"] = self.peaks[side]
            row[f"dip_{side}"] = round(dyn[f"dip_from_60s_high_{side}"], 6)
            ask = float(1 - other[0])
            row[side] = {"eligible": False}
            if ORIGINAL.min_ask <= ask <= ORIGINAL.max_ask and self.peaks[side] < ORIGINAL.max_prior_side_bid:
                row[side] = _side_entry_audit(
                    book, side, ORIGINAL.contracts, market["price_ranges"], fee_multiplier=fee,
                )
        return row


class Account:
    """One attempt per market. Broker transitions and reservations survive restarts."""

    def __init__(self, recipe: Recipe, store: OperationalStore, now: datetime):
        self.recipe = recipe
        self.id = recipe.experiment_id
        self.start = parse_utc(store.get_or_init_cohort_forward_start(self.id, recipe.digest, utc_iso(now)))
        self.broker = PaperBroker(
            experiment_id=self.id, store=store, initial_cash_usd=recipe.start,
            spec_hash=recipe.digest, execution_latency_ms=LATENCY_MS, order_timeout_ms=TIMEOUT_MS,
            target_roi=None if recipe.hold else recipe.entry.target_roi,
        )
        self.state = "waiting"
        self.ticker = None
        self.skipped_cash = False
        self.exit_attempts = 0

    def on_quote(self, market: dict, book: OrderBookState, ts: datetime, fee: Decimal, row: dict | None) -> None:
        broker, recipe = self.broker, self.recipe
        ticker, stamp = book.ticker, utc_iso(ts)
        eid = f"{self.id}:{ticker}"
        close = parse_utc(market["close_time"])
        if ts >= close or ts < self.start:
            return
        if ticker != self.ticker:
            self.ticker = ticker
            self.skipped_cash = False
            self.exit_attempts = sum(o.episode_id == eid and o.side_action == "sell" for o in broker.orders.values())
            self.state = "watching"
        if fee != broker.fee_multiplier:
            broker.set_fee_multiplier(fee)
        broker.on_book_arrival(book, stamp)
        if eid not in broker.episodes:
            if parse_utc(market["open_time"]) < self.start:
                self.state = "next_round"
                return
            if row is None:
                return
            chosen = _evaluate_spec_entry(recipe.entry, row)
            if not chosen:
                return
            side, limit, _ = chosen
            if net_buy_cost(limit, recipe.entry.contracts, multiplier=fee) > broker.available_cash_usd:
                self.state = "low_cash"
                self.skipped_cash = True
                return
            broker.submit_order_intent(
                intent_id=eid + ":entry", episode_id=eid, ticker=ticker, side=side, side_action="buy",
                quantity=recipe.entry.contracts, submitted_at_utc=stamp, limit_price=limit,
                reason=recipe.key, market_close_utc=market["close_time"],
            )
            self.state = "buying"
            return

        ep, meta = broker.episodes[eid], broker.episode_meta[eid]
        if meta["state"] != "open":
            self.state = meta["state"]
            return
        if broker.active_orders_for_episode(eid):
            return
        self.state = "holding"
        if recipe.hold or not ep.open_quantity:
            return
        bids = book.bids_descending(ep.side)
        if not bids or ts + timedelta(milliseconds=LATENCY_MS) >= close:
            return
        value = ep.evaluate_liquidation(bids)
        deadline = min(
            parse_utc(meta["opened_at_utc"]) + timedelta(seconds=recipe.entry.max_hold_seconds),
            close - timedelta(seconds=recipe.entry.close_buffer_seconds),
        )
        if value["target_met"]:
            reason = "target_3pct"
        elif value["fully_fillable"] and Decimal(value["net_return"]) <= recipe.entry.loss_stop_net_roi:
            reason = "loss_stop"
        elif ts >= deadline:
            reason = "time_deadline"
        elif ep.total_sold_qty > ZERO and meta.get("pending_exit_reason"):
            reason = meta["pending_exit_reason"]
        else:
            return
        self.exit_attempts += 1
        broker.submit_order_intent(
            intent_id=f"{eid}:exit:{self.exit_attempts}", episode_id=eid, ticker=ticker, side=ep.side,
            side_action="sell", quantity=ep.open_quantity, submitted_at_utc=stamp,
            reason=reason, market_close_utc=market["close_time"],
        )
        self.state = "selling"

    def settle(self, market: dict, now: datetime) -> None:
        result = normalized_terminal_market_result(market)
        close = parse_utc(market.get("close_time"))
        settled = parse_utc(market.get("settlement_ts")) or close
        if result and close and close <= now and settled <= now:
            self.broker.settle_market(market["ticker"], outcome_yes=result == "yes", settled_at_utc=utc_iso(settled))

    def scoreboard(self) -> dict[str, Any]:
        b, r = self.broker, self.recipe
        complete, unfilled, outstanding = [], 0, 0
        for eid, m in b.episode_meta.items():
            ep = b.episodes[eid]
            if m["state"] == "closed":
                complete.append((m["closed_at_utc"], ep.realized_net_proceeds_usd - ep.committed_cash_usd, ep, m))
            elif m["state"] == "cancelled_unfilled" and m["exit_reason"] != "unobserved_entry":
                unfilled += 1
            elif m["state"] == "open":
                outstanding += 1
        complete.sort(key=lambda item: item[0])
        pnl = fees = high = drop = ZERO
        exposed = sum((max(ZERO, ep.committed_cash_usd - ep.realized_net_proceeds_usd)
                       for ep in b.episodes.values() if ep.open_quantity > ZERO), ZERO)
        for _, gain, ep, _ in complete:
            pnl += gain
            fees += ep.total_fees_usd
            high = max(high, pnl)
            drop = max(drop, high - pnl)
        return {
            "key": r.key, "name": r.name, "start_minute": int(r.entry.min_seconds_elapsed / 60),
            "hold": r.hold, "start": str(r.start), "since": utc_iso(self.start), "state": self.state,
            "cash": str(b.cash_balance_usd), "available": str(b.available_cash_usd),
            "at_risk": str(exposed), "reserved": str(b.reserved_cash_usd),
            "attempts": len(b.episodes), "unfilled": unfilled, "open": outstanding,
            "trades": len(complete), "wins": sum(g > 0 for _, g, _, _ in complete),
            "losses": sum(g < 0 for _, g, _, _ in complete),
            "days": len({m["opened_at_utc"][:10] for _, _, _, m in complete}),
            "net": str(pnl), "fees": str(fees), "drawdown": str(drop),
            "recent": [
                {"closed": date, "side": ep.side, "size": str(ep.total_bought_qty), "cost": str(ep.committed_cash_usd),
                 "reason": m["exit_reason"], "net": str(gain), "fees": str(ep.total_fees_usd)}
                for date, gain, ep, m in reversed(complete[-10:])
            ],
        }
