"""Forward comparisons in a separate paper ledger. Never read or write a live account."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import hashlib
import json

from .economics import ONE, ZERO, minimum_exit_grid_bid, net_buy_cost, walk_book_to_sell
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .quiet import Account, LATENCY_MS, ORIGINAL, Quotes, TIMEOUT_MS
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso
from .walk_forward import WalkForwardPolicySpec, _evaluate_spec_entry, _side_entry_audit


@dataclass(frozen=True)
class Trial:
    key: str
    name: str
    group: str
    entry: WalkForwardPolicySpec
    hold: bool = False
    latency_ms: int = LATENCY_MS
    depth: D = ONE
    start: D = D("2000")

    @property
    def digest(self) -> str:
        spec = asdict(self)
        del spec["name"], spec["group"], spec["entry"]["label"]
        raw = json.dumps(["quiet-comparisons-v1", TIMEOUT_MS, spec], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    @property
    def experiment_id(self) -> str:
        return f"trial_{self.key}_{self.digest}"


# The usual band starts too high for 10% net even at a $1 payout. The lower
# band uses the one-cent grid, so all four arms there allow a one-cent spread.
CHEAPER = replace(ORIGINAL, min_ask=.85, max_ask=.89, max_spread=.01)
NO_GOAL = replace(ORIGINAL, target_roi=None)
UNTIL_RESULT = replace(NO_GOAL, max_hold_seconds=900, close_buffer_seconds=0)
TRIALS = (
    *(Trial(f"goal_{n}", "Original · 3% goal" if n == 3 else f"Aim for {n}%", "goals",
            replace(ORIGINAL, target_roi=D(n) / 100)) for n in (1, 2, 3, 4, 5, 7)),
    Trial("settle", "Wait for the result", "time", replace(UNTIL_RESULT, loss_stop_net_roi=None), hold=True),
    *(Trial(f"timer_{n}", f"Sell after {n} minute{'s' if n != 1 else ''}", "time",
            replace(NO_GOAL, max_hold_seconds=n * 60)) for n in (1, 3, 5)),
    Trial("stop_only", "Wait unless down 20%", "time", UNTIL_RESULT),
    *(Trial(f"stop_{n}", f"Sell if down {n}%", "loss",
            replace(ORIGINAL, loss_stop_net_roi=-D(n) / 100)) for n in (5, 10, 15)),
    Trial("no_stop", "Keep the 3% goal without a loss limit", "loss", replace(ORIGINAL, loss_stop_net_roi=None)),
    *(Trial(f"lower_{n}", f"Lower price · {n}% goal", "lower",
            replace(CHEAPER, target_roi=D(n) / 100)) for n in (3, 7, 10)),
    Trial("lower_settle", "Lower price · Wait for the result", "lower",
          replace(CHEAPER, target_roi=None, loss_stop_net_roi=None, max_hold_seconds=900, close_buffer_seconds=0),
          hold=True),
    Trial("slow", "Orders take 1.5 seconds", "fills", ORIGINAL, latency_ms=1500),
    Trial("half", "Half the contracts available", "fills", ORIGINAL, depth=D(".5")),
    *(Trial(f"size_{n}", f"$100 · Buy {n} contracts", "size",
            replace(ORIGINAL, contracts=D(n)), start=D("100")) for n in (5, 10, 25, 100)),
)


@dataclass(frozen=True)
class ImmediateTrial(Trial):
    # Never extend Trial's fields: they are hashed into the existing 25 IDs.
    precheck_ms: int = 0
    quote_window_ms: int = 1500
    execution: str = "arrival-book-v2"


@dataclass(frozen=True)
class ArrivalControl(Trial):
    execution: str = "arrival-control-v2"


EXECUTION_TRIALS = (
    ArrivalControl("exec_reference", "Original · Same start", "execution", ORIGINAL),
    ImmediateTrial("exec_fast", "Immediate orders · ¼ second", "execution", ORIGINAL),
    ImmediateTrial("exec_check", "Recheck price · 1½ seconds", "execution", ORIGINAL, precheck_ms=1250),
    *(ImmediateTrial(f"exec_{n}", f"$100 · Recheck and buy {n}", "execution",
                     replace(ORIGINAL, contracts=D(n)), start=D("100"), precheck_ms=1250)
      for n in (5, 10, 25, 100)),
)


class TrialQuotes(Quotes):
    def entry_row(self, book, now, market, fee):
        # Reuse the same causal observations. Fill in the lower band and any
        # side ruled out by the legacy 3% screen. Each trial checks its own goal.
        row = super().entry_row(book, now, market, fee)
        if row is None:
            return None
        for side, opposite in (("yes", "no"), ("no", "yes")):
            ask = float(ONE - book.best_bid_level(opposite)[0])
            in_range = CHEAPER.min_ask <= ask <= CHEAPER.max_ask or ORIGINAL.min_ask <= ask <= ORIGINAL.max_ask
            if in_range and not row[side]["eligible"] and self.peaks[side] < ORIGINAL.max_prior_side_bid:
                row[side] = _side_entry_audit(
                    book, side, ORIGINAL.contracts, market["price_ranges"], fee_multiplier=fee,
                    require_3pct_interior_bid=False,
                )
        return row


class TrialAccount(Account):
    """Shares only the price observations. Cash, orders, partial fills and exits are per trial."""

    def __init__(self, recipe: Trial, store: OperationalStore, now: datetime):
        self.recipe = recipe
        self.id = recipe.experiment_id
        self.start = parse_utc(store.get_or_init_cohort_forward_start(self.id, recipe.digest, utc_iso(now)))
        self.broker = PaperBroker(
            experiment_id=self.id, store=store, initial_cash_usd=recipe.start, spec_hash=recipe.digest,
            execution_latency_ms=recipe.latency_ms,
            order_timeout_ms=(recipe.latency_ms + recipe.quote_window_ms
                              if isinstance(recipe, ImmediateTrial) else TIMEOUT_MS),
            depth_haircut_fraction=recipe.depth, target_roi=recipe.entry.target_roi,
        )
        # The frozen walk-forward screen has a special case for 3%. Check price
        # feasibility for every goal below, using the actual exchange grid.
        self.screen = replace(recipe.entry, target_roi=None, contracts=ORIGINAL.contracts)
        self.state, self.ticker, self.exit_attempts = "waiting", None, 0
        self.immediate = isinstance(recipe, ImmediateTrial)
        self.checking = None
        self.missed_check = False
        self.skipped_cash = False
        self.arrival = None
        self.forced_exit = None
        if self.immediate:
            # A process restart loses the in-memory standing book.
            self.broker.cancel_unobserved_ioc(utc_iso(now))

    def interrupt(self, ts):
        self.checking = self.arrival = None
        self.broker.cancel_unobserved_ioc(utc_iso(ts))
        if self.state in ("buying", "selling"):
            self.state = "unknown_price" if self.state == "buying" else "holding"

    def _remember(self, order, book):
        if self.immediate:
            self.arrival = (parse_utc(order.arrival_due_utc), book.immutable_copy())

    def advance(self, ts, book=None):
        """Match once on the last continuous book known by the arrival instant."""
        if not self.arrival:
            return
        due, previous = self.arrival
        if ts < due:
            if book is not None:
                self.arrival = (due, book.immutable_copy())
            return
        standing = book if book is not None and ts == due else previous
        if (not standing.exchange_ts_ms or not -.25 <= due.timestamp() - standing.exchange_ts_ms / 1000 <= 1.5
                or not standing.is_usable or standing.crossed_book):
            self.interrupt(ts)
            return
        for event in self.broker.on_book_arrival(standing, utc_iso(due)):
            order = self.broker.orders[event["intent_id"]]
            if order.filled_qty > ZERO and order.reason in ("loss_stop", "time_deadline"):
                self.forced_exit = order.reason
        self.arrival = None
        if self.broker.has_active_orders:
            self.interrupt(ts)
        meta = self.broker.episode_meta[f"{self.id}:{standing.ticker}"]
        self.state = self._state(meta)

    @staticmethod
    def _state(meta):
        if meta.get("exit_reason") == "unobserved_entry":
            return "unknown_price"
        return "holding" if meta["state"] == "open" else meta["state"]

    def _checked(self, ts, signal):
        """Approximate time spent checking the account. No orders during this wait."""
        if not self.immediate or not self.recipe.precheck_ms:
            return True
        if self.checking is None:
            self.checking = (ts, signal)
            return False
        start, original = self.checking
        elapsed = (ts - start).total_seconds() * 1000
        if elapsed > self.recipe.precheck_ms + self.recipe.quote_window_ms or signal != original:
            self.missed_check |= signal != original
            self.checking = (ts, signal)
            return False
        self.checking = None
        return True

    def _failed_check(self):
        self.missed_check |= self.checking is not None
        self.checking = None

    def on_quote(self, market: dict, book: OrderBookState, ts: datetime, fee: D, row: dict | None) -> None:
        b, r = self.broker, self.recipe
        spec = r.entry
        ticker, stamp = book.ticker, utc_iso(ts)
        eid = f"{self.id}:{ticker}"
        close = parse_utc(market["close_time"])
        if ts >= close or ts < self.start:
            return
        if ticker != self.ticker:
            if self.immediate and b.has_active_orders:
                self.interrupt(ts)
            self.ticker = ticker
            self.checking = None
            self.missed_check = False
            self.skipped_cash = False
            self.exit_attempts = sum(o.episode_id == eid and o.side_action == "sell" for o in b.orders.values())
            if self.immediate:
                self.forced_exit = next((o.reason for o in b.orders.values()
                                         if o.episode_id == eid and o.side_action == "sell" and o.filled_qty > ZERO
                                         and o.reason in ("loss_stop", "time_deadline")), None)
            self.state = "watching"
        if self.immediate:
            if fee != b.fee_multiplier:
                self.interrupt(ts)
            self.advance(ts, book)
        if fee != b.fee_multiplier:
            b.set_fee_multiplier(fee)
        if not self.immediate:
            b.on_book_arrival(book, stamp)
        # As in the desk, check the latest signal only when the simulated
        # account lookup has finished, not on every intervening price tick.
        if self.checking is not None:
            if ts < self.checking[0] + timedelta(milliseconds=r.precheck_ms):
                return
        if eid not in b.episodes:
            if parse_utc(market["open_time"]) < self.start:
                self.state = "next_round"
                return
            chosen = _evaluate_spec_entry(self.screen, row) if row else None
            if not chosen:
                self._failed_check()
                return
            side, limit, audit = chosen
            if spec.contracts != ORIGINAL.contracts:
                # All size tests wait for the same full-size signal. Price only
                # the contracts this account would actually try to purchase.
                audit = _side_entry_audit(
                    book, side, spec.contracts, market["price_ranges"], fee_multiplier=fee,
                    require_3pct_interior_bid=False,
                )
                if not audit["eligible"]:
                    self._failed_check()
                    return
                limit = audit["worst_fill_ask"]
            if spec.target_roi is not None and minimum_exit_grid_bid(
                audit["committed_c"], spec.contracts, target_roi=spec.target_roi,
                price_ranges=market["price_ranges"], multiplier=fee,
            ) is None:
                self.state = "no_room"
                self._failed_check()
                return
            cushion = D(".01") if self.immediate else ZERO
            if net_buy_cost(limit, spec.contracts, multiplier=fee) + cushion > b.available_cash_usd:
                self.state = "low_cash"
                self.skipped_cash = True
                self.checking = None
                return
            if not self._checked(ts, (side, limit)):
                return
            order = b.submit_order_intent(
                intent_id=eid + ":entry", episode_id=eid, ticker=ticker, side=side, side_action="buy",
                quantity=spec.contracts, submitted_at_utc=stamp, limit_price=limit,
                reason=r.key, market_close_utc=market["close_time"],
                time_in_force="ioc" if self.immediate else "gtc",
            )
            self._remember(order, book)
            self.state = "buying"
            self.missed_check = False
            return

        ep, meta = b.episodes[eid], b.episode_meta[eid]
        if meta["state"] != "open":
            self.state = self._state(meta)
            return
        if b.active_orders_for_episode(eid):
            return
        self.state = "holding"
        if r.hold or not ep.open_quantity or ts + timedelta(milliseconds=r.latency_ms) >= close:
            return
        bids = book.bids_descending(ep.side)
        if not bids:
            self.checking = None
            return
        value = ep.evaluate_liquidation(bids)
        deadline = min(
            parse_utc(meta["opened_at_utc"]) + timedelta(seconds=spec.max_hold_seconds),
            close - timedelta(seconds=spec.close_buffer_seconds),
        )
        if self.immediate and self.forced_exit:
            reason = self.forced_exit
        elif spec.target_roi is not None and value["target_met"]:
            reason = f"target_{int(spec.target_roi * 100)}pct"
        elif (spec.loss_stop_net_roi is not None and value["fully_fillable"]
              and D(value["net_return"]) <= spec.loss_stop_net_roi):
            reason = "loss_stop"
        elif ts >= deadline:
            reason = "time_deadline"
        elif not self.immediate and ep.total_sold_qty > ZERO and meta.get("pending_exit_reason"):
            reason = meta["pending_exit_reason"]
        else:
            self.checking = None
            return
        floor = None
        if self.immediate:
            floor = walk_book_to_sell(bids, ep.open_quantity, multiplier=fee).worst_fill_price
            if floor is None:
                return
        self.exit_attempts += 1
        order = b.submit_order_intent(
            intent_id=f"{eid}:exit:{self.exit_attempts}", episode_id=eid, ticker=ticker, side=ep.side,
            side_action="sell", quantity=ep.open_quantity, submitted_at_utc=stamp,
            reason=reason, market_close_utc=market["close_time"],
            limit_price=floor, time_in_force="ioc" if self.immediate else "gtc",
        )
        self._remember(order, book)
        self.state = "selling"

    def finished(self, excluded=()):
        """Match only identical entries, including time and actual quantity and cost."""
        result = {}
        for eid, meta in self.broker.episode_meta.items():
            if meta["state"] != "closed" or eid in excluded:
                continue
            ep = self.broker.episodes[eid]
            key = (ep.ticker, meta["opened_at_utc"], ep.side, ep.total_bought_qty, ep.committed_cash_usd)
            result[key] = ep.realized_net_proceeds_usd - ep.committed_cash_usd
        return result

    def scoreboard(self):
        r = self.recipe
        spec = r.entry
        return {
            **super().scoreboard(), "group": r.group, "latency": r.latency_ms, "depth": int(r.depth * 100),
            "quantity": int(spec.contracts),
            "target": int(spec.target_roi * 100) if spec.target_roi is not None else None,
            "stop": int(-spec.loss_stop_net_roi * 100) if spec.loss_stop_net_roi is not None else None,
            "minutes": spec.max_hold_seconds // 60 if spec.close_buffer_seconds else None,
            "immediate": self.immediate, "check_ms": getattr(r, "precheck_ms", 0),
            "unknown_buys": sum(o.state == "cancelled_unobserved" and o.side_action == "buy"
                                for o in self.broker.orders.values()),
            "unknown_sales": sum(o.state == "cancelled_unobserved" and o.side_action == "sell"
                                 for o in self.broker.orders.values()),
        }


def _solo(outcomes, other, seen, current_ticker, health):
    """A different side, unfinished trade or unknown fill is still an attempt."""
    groups = {}
    count, net = 0, ZERO
    for (ticker, _, _), (pnl, _) in outcomes.items():
        if ticker == current_ticker or ticker in seen:
            continue
        reason = health.skip_reason(other, ticker) if health else "other"
        group = groups.setdefault(reason, {"count": 0, "net": ZERO})
        group["count"] += 1
        group["net"] += pnl
        count += 1
        net += pnl
    for group in groups.values():
        group["net"] = str(group["net"])
    return {"count": count, "net": str(net), "reasons": groups}


def comparison(accounts: list[TrialAccount], *, current_ticker=None, health=None) -> list[dict]:
    by_key = {a.recipe.key: a for a in accounts}
    finished, seen = {}, {}
    # Separate from exact matches: compare completed attempts at the same
    # signal even if quantity differs or one of the orders never filled.
    attempts = {}
    for a in accounts:
        outcomes = {}
        unknown = {o.episode_id for o in a.broker.orders.values() if o.state == "cancelled_unobserved"}
        finished[a.recipe.key] = a.finished(unknown)
        seen[a.recipe.key] = {ep.ticker for ep in a.broker.episodes.values()}
        for eid, meta in a.broker.episode_meta.items():
            if eid in unknown or meta["state"] not in ("closed", "cancelled_unfilled"):
                continue
            ep = a.broker.episodes[eid]
            # The extra account check deliberately changes the submission time.
            # Each account can attempt only one purchase in a round.
            when = None if a.recipe.group == "execution" else meta["opened_at_utc"]
            outcomes[ep.ticker, when, ep.side] = (
                ep.realized_net_proceeds_usd - ep.committed_cash_usd, meta["state"] == "cancelled_unfilled")
        attempts[a.recipe.key] = outcomes
    results = []
    for account in accounts:
        item = account.scoreboard()
        all_returns = account.finished()
        returns = finished[item["key"]]
        reference = {"lower": "lower_3", "size": "size_100",
                     "execution": "exec_reference"}.get(item["group"], "goal_3")
        baseline = finished[reference]
        shared = returns.keys() & baseline.keys()
        own, control = attempts[item["key"]], attempts[reference]
        paired = own.keys() & control.keys()
        difference = sum((returns[k] - baseline[k] for k in shared), ZERO)
        item.update(
            control_only=_solo(control, account, seen[item["key"]], current_ticker, health),
            own_only=_solo(own, by_key[reference], seen[reference], current_ticker, health),
            paired=len(paired), paired_misses=sum(own[k][1] for k in paired),
            paired_net=str(sum((own[k][0] for k in paired), ZERO)),
            control_net=str(sum((control[k][0] for k in paired), ZERO)),
            control_misses=sum(control[k][1] for k in paired),
            reference=reference, matched=len(shared), difference=str(difference) if shared else None,
            worst=str(min(all_returns.values())) if all_returns else None,
            hits=(sum(value >= key[-1] * account.recipe.entry.target_roi for key, value in all_returns.items())
                  if item["target"] is not None else None),
        )
        results.append(item)
    return results
