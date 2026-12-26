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
    entry: WalkForwardPolicySpec
    hold: bool = False
    latency_ms: int = LATENCY_MS
    depth: D = ONE
    start: D = D("2000")

    @property
    def digest(self) -> str:
        spec = asdict(self)
        del spec["name"], spec["entry"]["label"]
        raw = json.dumps(["quiet-comparisons-v1", TIMEOUT_MS, spec], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    @property
    def experiment_id(self) -> str:
        return f"trial_{self.key}_{self.digest}"


NO_LOSS_LIMIT = replace(ORIGINAL, loss_stop_net_roi=None)
TRIALS = (
    Trial("settle", "Wait for the result",
          replace(NO_LOSS_LIMIT, target_roi=None, max_hold_seconds=900, close_buffer_seconds=0), hold=True),
    Trial("no_stop", "Keep the 3% goal without a loss limit", NO_LOSS_LIMIT),
)


@dataclass(frozen=True)
class ImmediateTrial(Trial):
    """One try at the price on arrival, after a check that takes as long as Live's. Fair test and recipe tests use it."""
    # Never extend Trial's fields. They are hashed into the identities of the running accounts.
    precheck_ms: int = 1250
    quote_window_ms: int = 1500
    execution: str = "arrival-book-v2"


class TrialQuotes(Quotes):
    def entry_row(self, book, now, market, fee):
        # Reuse the same causal observations. Fill in any side ruled out by
        # the first accounts' 3% screen. Each trial checks its own goal.
        row = super().entry_row(book, now, market, fee)
        if row is None:
            return None
        for side, opposite in (("yes", "no"), ("no", "yes")):
            ask = float(ONE - book.best_bid_level(opposite)[0])
            if (ORIGINAL.min_ask <= ask <= ORIGINAL.max_ask and not row[side]["eligible"]
                    and self.peaks[side] < ORIGINAL.max_prior_side_bid):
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
        self.broker.on_book_arrival(standing, utc_iso(due))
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
        if not self.immediate:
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
        if spec.target_roi is not None and value["target_met"]:
            reason = f"target_{int(spec.target_roi * 100)}pct"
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
