"""Replay the existing practice desk against sealed, receipt-ordered order books."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
import tempfile

from ..lab_accounts import Copy
from ..lab_plan import ALL
from ..quiet_trial_worker import TrialRound
from ..quiet_worker import ACCOUNT_ERRORS
from ..storage import OperationalStore, normalized_terminal_market_result
from ..time_utils import parse_utc
from .source import Unusable, records


class Account(Copy):
    """Fresh per-round brokers. Record reservations and the liquidity seen at submission."""
    spread = None
    depth = None
    reserved = D(0)

    def _remember(self, order, book):
        super()._remember(order, book)
        self.pending.add(self)
        if order.side_action == "buy":
            asks = book.asks_ascending(order.side)
            bid = book.best_bid_level(order.side)
            self.spread = asks[0][0] - bid[0] if asks and bid else None
            self.depth = sum(q for p, q in asks if p <= order.limit_price)
            self.reserved = self.broker.reserved_cash_usd

    def on_quote(self, market, book, ts, fee, row):
        # Avoid running dozens of identical no-op checks on every frame.
        if not self.arrival and not self.checking and not self.broker.episodes and not row:
            return
        super().on_quote(market, book, ts, fee, row)


class Replay(TrialRound):
    def __init__(self, market, accounts):
        super().__init__(market, accounts, started_at=parse_utc(market["open_time"]))
        self.pending = set()
        for account in accounts:
            account.pending = self.pending

    def track_arrivals(self, ts, boundary):
        if self.pending:
            super().track_arrivals(ts, boundary)
            self.pending.intersection_update(a for a in self.arrivals if a.arrival)


def make_desk(store, market, i, name, spec, state):
    plan = dict(start=market["open_time"], end=market["close_time"], cap=spec["cap"])
    desk = []
    for j, ((key, size), cash) in enumerate(zip(spec["slots"], state["slots"], strict=True)):
        a = Account(f"r{i}_{j}", ALL[key], cash, size, store, plan, parse_utc(plan["start"]), desk)
        if name == "stress":
            a.recipe = replace(a.recipe, latency_ms=1500, depth=D(".5"))
            a.broker.execution_latency_ms = 1500
            a.broker.order_timeout_ms = 3000
            a.broker.depth_haircut_fraction = D(".5")
        desk.append(a)
    return desk


def exclude(specs, name, missing, reason):
    # Require a complete panel during discovery. Auxiliary validation
    # simulations do not determine which primary observations count.
    if "benchmark" not in specs or name in ("100", "benchmark"):
        raise Unusable(reason)
    missing[name] = reason


def finish(desk, market, state):
    events = []
    cash = []
    for a, before in zip(desk, state["slots"], strict=True):
        a.settle(market, parse_utc(market["settlement_ts"]))
        b = a.broker
        e = a.event(market["ticker"])
        if e.get("unknown") or e["state"] in {"held", "pending", "unknown"} or b.has_active_orders:
            raise Unusable("Uncertain execution")
        net = D(e.get("net") or 0)
        if b.reserved_cash_usd or b.available_cash_usd < 0 or b.available_cash_usd != D(before) + net:
            raise Unusable("Unreconciled wallet")
        cash.append(b.available_cash_usd)
        orders = list(b.orders.values())
        events.append(dict(e, key=a.source.key, size=int(a.recipe.entry.contracts), spread=a.spread,
                           depth=a.depth, reserved=a.reserved, changed=a.missed_check,
                           partial=sum(0 < o.filled_qty < o.requested_qty for o in orders),
                           cancelled=sum(o.remaining_qty > 0 for o in orders),
                           orders=len(orders), busy=a.block in ("busy", "opposite", "cap")))
    return dict(events=events, wallet=dict(state, slots=cash))


def replay(root, market, specs, checkpoint):
    close = parse_utc(market["close_time"])
    settled = parse_utc(market.get("settlement_ts"))
    # No capital from a late settlement can fund a subsequent entry.
    if not normalized_terminal_market_result(market) or not settled or not close <= settled <= close + timedelta(seconds=90):
        raise Unusable("Missing or late settlement")
    if not market.get("price_ranges_json"):
        raise Unusable("Missing price grid")
    # Neither the trading rules nor their quote source sees the outcome.
    facts = {k: market[k] for k in ("ticker", "open_time", "close_time")}
    facts["price_ranges"] = json.loads(market["price_ranges_json"])
    with tempfile.TemporaryDirectory() as folder, closing(OperationalStore(Path(folder) / "scratch.db")) as store:
        groups, results, missing = {}, {}, {}
        for i, (name, (spec, state)) in enumerate(specs.items()):
            try:
                groups[name] = make_desk(store, facts, i, name, spec, state)
            except ACCOUNT_ERRORS:
                exclude(specs, name, missing, "Wallet setup failed")
        r = Replay(facts, [a for desk in groups.values() for a in desk])
        fingerprint = hashlib.sha256()
        audit = consume(r, records(root, facts, fingerprint), checkpoint)
        audit["tape_sha256"] = fingerprint.hexdigest()
        for name, desk in groups.items():
            try:
                if any(id(a) in r.failed or a.arrival for a in desk):
                    raise Unusable("Failed or unfinished account")
                results[name] = finish(desk, market, specs[name][1])
            except Unusable as exc:
                exclude(specs, name, missing, str(exc))
            except ACCOUNT_ERRORS:
                exclude(specs, name, missing, "Wallet settlement failed")
        return dict(audit=audit, results=results, arm_exclusions=missing)


def consume(r, tape, checkpoint):
    first = last_fee = None
    carry = lag_ms = invalid = missing_clock = 0
    frames = 0
    for rec in tape:
        frames += 1
        if frames % 8192 == 0:
            checkpoint()
        ts = parse_utc(rec["received_at_utc"])
        if not ts:
            raise Unusable("Invalid receipt time")
        if ts >= r.close:
            continue
        boundary = rec.get("batch_eval_boundary") is True
        if boundary:
            if "eval_fee_confirmed" in rec:
                last_fee = ts if rec["eval_fee_confirmed"] is True else None
            gate, received = rec.get("eval_gate_mono_ns"), rec.get("adapter_mono_ns")
            if type(gate) is int and type(received) is int:
                lag_ms = max(lag_ms, (gate - received) / 1e6)
            else:
                missing_clock += 1
        before = r.samples
        r.consume(rec, ts)
        if r.gaps or not r.complete:
            raise Unusable("Tape gap or interrupted round")
        if boundary and ts >= r.opened:
            if r.samples == before:
                invalid += 1
            else:
                first = first or ts
                if not last_fee:
                    raise Unusable("Missing fee confirmation")
                carry = max(carry, (ts - last_fee).total_seconds())
    if not first:
        raise Unusable("No usable book")
    tail = (r.close - r.last_sample).total_seconds()
    if max(tail, r.longest_pause) >= 5:
        raise Unusable("Book pause ≥5s")
    if carry >= 5:
        raise Unusable("Fee confirmation ≥5s old")
    if lag_ms > 1500 or missing_clock:
        raise Unusable("Missing or delayed collector timing")
    r.caught_up(r.close + timedelta(seconds=2))
    return dict(samples=r.samples, frames=frames, delayed=r.delayed, rejected=invalid,
                opening=(first - r.opened).total_seconds(), closing=tail, pause=r.longest_pause,
                max_fee_age=round(carry, 3), max_gate_ms=round(lag_ms, 2))
