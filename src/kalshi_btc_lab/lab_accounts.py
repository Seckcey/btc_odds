"""Solo and constrained desk copies. No exchange or live application imports."""
from dataclasses import replace
from decimal import Decimal as D

from .economics import ZERO, minimum_exit_grid_bid, net_buy_cost
from .lab_plan import ALL, family
from .quiet import RECIPES, ORIGINAL
from .quiet_trials import ImmediateTrial, TrialAccount
from .time_utils import parse_utc, utc_iso
from .walk_forward import _evaluate_spec_entry, _side_entry_audit


def copies(plan, store, now):
    desk = []
    solo = [Copy(key, r, plan["budget"], plan["size"], store, plan, now) for key, r in ALL.items()]
    for i, slot in enumerate(plan["slots"], 1):
        desk.append(Copy(f"slot{i}", ALL[slot["key"]], slot["cash"], slot["size"], store, plan, now, desk))
    return solo + desk


class Copy(TrialAccount):
    def __init__(self, key, source, cash, size, store, plan, now, desk=None):
        self.key, self.source, self.desk = key, source, desk
        self.cap = D(plan["cap"]) if plan["cap"] and desk is not None else None
        self.end = parse_utc(plan["end"])
        self.block = self.signal = None
        # Size and timing variants intentionally converge where their rules match.
        # Retain the two artificial stress cases outside the common ranking.
        spec = replace(source.entry, contracts=D(size))
        trial = ImmediateTrial(key, source.name, getattr(source, "group", "first"), spec, source.hold,
                               latency_ms=1500 if source.key == "slow" else 250,
                               depth=D(".5") if source.key == "half" else D(1),
                               start=D(cash), precheck_ms=1250)
        start = parse_utc(plan["start"])
        store.get_or_init_cohort_forward_start(trial.experiment_id, trial.digest, utc_iso(start))
        # Reopening an interrupted order must record the restart time, not
        # backdate its cancellation to the start of the experiment.
        super().__init__(trial, store, now)
        if source in RECIPES:
            self.screen = source.entry
        self.family = family(source)
        self.goal_skip = False
        self.last_seen = None
        self.prior_held = False
        self.unconfirmed = set()

    def previous_position(self):
        return any(ep.ticker != self.last_seen and ep.ticker not in self.unconfirmed and ep.open_quantity > 0
                   for ep in self.broker.episodes.values())

    def expire(self, ticker):
        # Keep the debit in the paper wallet. Do not let unknown proceeds
        # finance another purchase or put the whole slot on hold forever.
        self.unconfirmed.add(ticker)
        self.prior_held = self.previous_position()

    def busy_signal(self, row, market, book, fee):
        """Match TrialAccount's full-size screen, chosen-size repricing and goal checks."""
        chosen = _evaluate_spec_entry(self.screen, row)
        if not chosen:
            return None
        side, limit, audit = chosen
        spec = self.recipe.entry
        if spec.contracts != ORIGINAL.contracts:
            audit = _side_entry_audit(book, side, spec.contracts, market["price_ranges"],
                                      fee_multiplier=fee, require_3pct_interior_bid=False)
            if not audit["eligible"]:
                return None
            limit = audit["worst_fill_ask"]
        if spec.target_roi is not None and minimum_exit_grid_bid(
            audit["committed_c"], spec.contracts, target_roi=spec.target_roi,
            price_ranges=market["price_ranges"], multiplier=fee,
        ) is None:
            self.goal_skip = True
            return None
        return side, limit

    def on_quote(self, market, book, ts, fee, row):
        if book.ticker != self.last_seen:
            self.last_seen = book.ticker
            self.goal_skip = self.prior_held = False
            self.block = self.signal = None
            if self.desk is not None:
                self.prior_held = self.previous_position()
        if ts >= self.end:
            return
        if self.desk is not None:
            if self.prior_held:
                self.block = "settling"
                return
            # One order at a time, including sales. The next usable quote can retry.
            if any(a is not self and a.broker.has_active_orders for a in self.desk):
                self.checking = None
                if row and f"{self.id}:{book.ticker}" not in self.broker.episodes:
                    signal = self.busy_signal(row, market, book, fee)
                    if signal:
                        self.block = self.constraint(book.ticker, *signal, fee) or "busy"
                        self.signal = dict(at=utc_iso(ts), side=signal[0], limit=str(signal[1]))
                return
        if self.block == "settling":
            self.block = None
        if self.state in ("no_room", "low_cash") and f"{self.id}:{book.ticker}" not in self.broker.episodes:
            self.state = "watching"
        super().on_quote(market, book, ts, fee, row)
        self.goal_skip |= self.state == "no_room"
        if self.state == "no_room":
            self.block = "goal"
        if self.state == "low_cash":
            self.block = "cash"

    def settle(self, market, now):
        if market["ticker"] in self.unconfirmed:
            return
        super().settle(market, now)
        if self.prior_held:
            self.prior_held = self.previous_position()

    def constraint(self, ticker, side, limit, fee):
        size = self.recipe.entry.contracts
        need = net_buy_cost(limit, size, multiplier=fee) + D(".01") + size * D(".0001")
        block = None
        if need > self.broker.available_cash_usd:
            block = "cash"
        if self.desk is not None:
            spent = ZERO
            for a in self.desk:
                ep = a.broker.episodes.get(f"{a.id}:{ticker}")
                if ep and ep.committed_cash_usd > 0:
                    spent += ep.committed_cash_usd
                    if ep.side != side:
                        block = "opposite"
            if not block and self.cap and spent + need > self.cap:
                block = "cap"
        return block

    def _checked(self, ts, signal):
        side, limit = signal
        self.signal = dict(at=utc_iso(ts), side=side, limit=str(limit))
        block = self.constraint(self.ticker, side, limit, self.broker.fee_multiplier)
        if block:
            self.block, self.checking = block, None
            return False
        self.block = "recheck"
        return super()._checked(ts, signal)

    def event(self, ticker):
        """Include every confirmed debit, even when a round is excluded from comparison."""
        b = self.broker
        eid = f"{self.id}:{ticker}"
        ep = b.episodes.get(eid)
        if ep is None:
            why = "skip"
            if self.last_seen == ticker:
                why = self.block or ("cash" if self.ticker == ticker and self.skipped_cash
                                     else "recheck" if self.ticker == ticker and self.missed_check
                                     else "goal" if self.goal_skip else "skip")
            return dict(state=why, signal=self.signal if self.last_seen == ticker else None)
        meta = b.episode_meta[eid]
        entry = b.orders[eid + ":entry"]
        unknown = meta.get("exit_reason") == "unobserved_entry"
        # An interrupted sale may later settle. Its realized paper amount still
        # belongs in cash, but the unobserved execution is not a clean comparison.
        orders = b.active_orders_for_episode(eid)
        if unknown:
            state = "unknown"
        elif meta["state"] == "closed":
            state = "closed"
        elif meta["state"] == "cancelled_unfilled":
            state = "miss"
        else:
            state = "pending" if orders else "held"
        trades = [o for o in b.orders.values() if o.episode_id == eid]
        return dict(state=state, at=entry.submitted_at_utc, side=ep.side, limit=str(entry.limit_price),
                    filled=entry.fills[0]["at_utc"] if entry.fills else None,
                    price=str(sum(D(f["price"]) * D(f["qty"]) for f in entry.fills) / ep.total_bought_qty)
                    if ep.total_bought_qty else None,
                    qty=str(ep.total_bought_qty), cost=str(ep.committed_cash_usd),
                    fee=str(ep.total_fees_usd), reason=meta.get("exit_reason"),
                    unknown=any(o.state == "cancelled_unobserved" for o in trades),
                    closed=meta.get("closed_at_utc"), received=str(ep.realized_net_proceeds_usd),
                    net=str(ep.realized_net_proceeds_usd - ep.committed_cash_usd) if state == "closed" else None)
