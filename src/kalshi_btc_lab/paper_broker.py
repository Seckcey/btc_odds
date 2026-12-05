"""Conservative paper broker with latency, depth haircuts, idempotent intents, and episode accounting."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, ROUND_FLOOR
from typing import Any

from .economics import (
    DEFAULT_TARGET_ROI,
    DIRECT_PRECISION,
    ONE,
    ZERO,
    OrderFeeAccumulator,
    PositionEpisodeLedger,
    net_buy_cost,
    to_decimal,
    validate_price,
    validate_quantity,
)
from .orderbook import OrderBookState
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso


@dataclass
class PaperOrderIntent:
    """Idempotent paper order intent with arrival delay and cash reservation."""

    intent_id: str
    experiment_id: str
    episode_id: str
    ticker: str
    side: str
    side_action: str
    requested_qty: Decimal
    submitted_at_utc: str
    arrival_due_utc: str
    expires_at_utc: str
    reason: str
    limit_price: Decimal | None = None
    filled_qty: Decimal = ZERO
    reserved_cash_usd: Decimal = ZERO
    spent_cash_usd: Decimal = ZERO
    state: str = "pending"
    updated_at_utc: str = ""
    fills: list[dict[str, Any]] = field(default_factory=list)
    fee_accumulator: OrderFeeAccumulator | None = field(default=None, repr=False)

    @property
    def remaining_qty(self) -> Decimal:
        return self.requested_qty - self.filled_qty

    @property
    def is_active(self) -> bool:
        return self.state in ("pending", "partially_filled") and self.remaining_qty > ZERO

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "experiment_id": self.experiment_id,
            "episode_id": self.episode_id,
            "ticker": self.ticker,
            "side": self.side,
            "side_action": self.side_action,
            "requested_qty": format(self.requested_qty, "f"),
            "filled_qty": format(self.filled_qty, "f"),
            "limit_price": format(self.limit_price, "f") if self.limit_price is not None else None,
            "state": self.state,
            "submitted_at_utc": self.submitted_at_utc,
            "arrival_due_utc": self.arrival_due_utc,
            "updated_at_utc": self.updated_at_utc or self.submitted_at_utc,
            "reason": self.reason,
            "details": {
                "reserved_cash_usd": format(self.reserved_cash_usd, "f"),
                "spent_cash_usd": format(self.spent_cash_usd, "f"),
                "fills": self.fills,
            },
        }


class PaperBroker:
    """Simulated order/position state machine enforcing conservative execution rules."""

    def __init__(
        self,
        *,
        experiment_id: str,
        initial_cash_usd: object = Decimal("2000.0000"),
        execution_latency_ms: int = 250,
        order_timeout_ms: int = 5000,
        depth_haircut_fraction: object = ONE,
        balance_precision: object = DIRECT_PRECISION,
        fee_multiplier: object = ONE,
        target_roi: object = DEFAULT_TARGET_ROI,
        store: OperationalStore | None = None,
        persist_to_store: bool = True,
    ) -> None:
        self.experiment_id = experiment_id
        self.cash_balance_usd = validate_quantity(initial_cash_usd)
        self.reserved_cash_usd = ZERO
        self.execution_latency_ms = int(execution_latency_ms)
        self.order_timeout_ms = int(order_timeout_ms)
        self.depth_haircut_fraction = validate_quantity(depth_haircut_fraction)
        if not ZERO < self.depth_haircut_fraction <= ONE:
            raise ValueError("depth_haircut_fraction must be in (0, 1]")
        self.balance_precision = to_decimal(balance_precision)
        self.fee_multiplier = validate_quantity(fee_multiplier)
        self.target_roi = validate_quantity(target_roi)
        self.store = store if persist_to_store else None

        self.orders: dict[str, PaperOrderIntent] = {}
        self.episodes: dict[str, PositionEpisodeLedger] = {}
        self.episode_meta: dict[str, dict[str, Any]] = {}

        # Separate non-inflated statistical counters
        self.orders_submitted_count = 0
        self.fills_recorded_count = 0
        self.contracts_traded_count = Decimal("0")
        self.completed_episodes_count = 0

    @property
    def available_cash_usd(self) -> Decimal:
        return self.cash_balance_usd - self.reserved_cash_usd

    def active_orders_for_episode(self, episode_id: str) -> list[PaperOrderIntent]:
        return [o for o in self.orders.values() if o.episode_id == episode_id and o.is_active]

    def open_episode_for_ticker(self, ticker: str) -> PositionEpisodeLedger | None:
        for ep_id, ledger in self.episodes.items():
            meta = self.episode_meta[ep_id]
            if ledger.ticker == ticker and meta["state"] == "open":
                return ledger
        return None

    def _persist_order(self, order: PaperOrderIntent) -> None:
        if self.store is not None:
            self.store.upsert_paper_order(order.to_storage_dict())

    def _persist_episode(self, episode_id: str) -> None:
        if self.store is None:
            return
        ledger = self.episodes[episode_id]
        meta = self.episode_meta[episode_id]
        self.store.upsert_paper_episode(
            {
                "episode_id": episode_id,
                "experiment_id": self.experiment_id,
                "ticker": ledger.ticker,
                "side": ledger.side,
                "state": meta["state"],
                "opened_at_utc": meta["opened_at_utc"],
                "closed_at_utc": meta.get("closed_at_utc"),
                "committed_cash_usd": format(ledger.committed_cash_usd, "f"),
                "realized_net_proceeds_usd": format(ledger.realized_net_proceeds_usd, "f"),
                "open_quantity": format(ledger.open_quantity, "f"),
                "total_fees_usd": format(ledger.total_fees_usd, "f"),
                "exit_reason": meta.get("exit_reason"),
                "details": {
                    "buy_fill_count": ledger.buy_fill_count,
                    "sell_fill_count": ledger.sell_fill_count,
                    "history": ledger.history,
                },
            }
        )

    def submit_order_intent(
        self,
        *,
        intent_id: str,
        episode_id: str,
        ticker: str,
        side: str,
        side_action: str,
        quantity: object,
        submitted_at_utc: str,
        reason: str,
        limit_price: object | None = None,
    ) -> PaperOrderIntent:
        """Register an idempotent buy/sell order intent with cash/position reservation."""
        if intent_id in self.orders:
            return self.orders[intent_id]

        if side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
        if side_action not in ("buy", "sell"):
            raise ValueError(f"side_action must be 'buy' or 'sell', got {side_action!r}")

        qty = validate_quantity(quantity)
        if qty <= ZERO:
            raise ValueError("Order quantity must be positive")
        lim = validate_price(limit_price) if limit_price is not None else None

        sub_dt = parse_utc(submitted_at_utc)
        if sub_dt is None:
            raise ValueError(f"Invalid submitted_at_utc: {submitted_at_utc!r}")
        arrival_dt = sub_dt + timedelta(milliseconds=self.execution_latency_ms)
        expires_dt = sub_dt + timedelta(milliseconds=self.order_timeout_ms)

        if any(o.side_action == side_action for o in self.active_orders_for_episode(episode_id)):
            raise ValueError(f"Active unacknowledged {side_action} order already pending for episode {episode_id}")

        reserve = ZERO
        if side_action == "buy":
            worst_price = lim if lim is not None else ONE
            reserve = net_buy_cost(
                worst_price,
                qty,
                precision=self.balance_precision,
                multiplier=self.fee_multiplier,
            )
            if reserve > self.available_cash_usd:
                raise ValueError(
                    f"Insufficient available paper cash ({self.available_cash_usd}) for order reserve ({reserve})"
                )
            self.reserved_cash_usd += reserve
            if episode_id not in self.episodes:
                self.episodes[episode_id] = PositionEpisodeLedger(
                    episode_id=episode_id,
                    ticker=ticker,
                    side=side,
                    target_roi=self.target_roi,
                    balance_precision=self.balance_precision,
                    fee_multiplier=self.fee_multiplier,
                )
                self.episode_meta[episode_id] = {
                    "state": "open",
                    "opened_at_utc": submitted_at_utc,
                    "closed_at_utc": None,
                    "exit_reason": None,
                    "target_exit_reason_hint": reason,
                }
        else:
            if episode_id not in self.episodes:
                raise ValueError(f"Unknown episode for sell intent: {episode_id}")
            ledger = self.episodes[episode_id]
            pending_sell = sum(
                (o.remaining_qty for o in self.active_orders_for_episode(episode_id) if o.side_action == "sell"),
                ZERO,
            )
            if qty + pending_sell > ledger.open_quantity:
                raise ValueError("Requested sell exceeds open unencumbered position quantity")
            self.episode_meta[episode_id]["pending_exit_reason"] = reason

        intent = PaperOrderIntent(
            intent_id=intent_id,
            experiment_id=self.experiment_id,
            episode_id=episode_id,
            ticker=ticker,
            side=side,
            side_action=side_action,
            requested_qty=qty,
            limit_price=lim,
            reserved_cash_usd=reserve,
            submitted_at_utc=submitted_at_utc,
            arrival_due_utc=utc_iso(arrival_dt),
            expires_at_utc=utc_iso(expires_dt),
            updated_at_utc=submitted_at_utc,
            reason=reason,
        )
        self.orders[intent_id] = intent
        self.orders_submitted_count += 1
        if self.store is not None:
            self.store.increment_counter("orders_submitted", 1)
            self._persist_episode(episode_id)
            self._persist_order(intent)
        return intent

    def _release_unused_reserve(self, order: PaperOrderIntent) -> None:
        if order.reserved_cash_usd > ZERO:
            self.reserved_cash_usd = max(ZERO, self.reserved_cash_usd - order.reserved_cash_usd)
            order.reserved_cash_usd = ZERO

    def _cancel_episode_if_unfilled(self, episode_id: str, closed_at_utc: str) -> None:
        ledger = self.episodes.get(episode_id)
        meta = self.episode_meta.get(episode_id)
        if ledger is None or meta is None:
            return
        has_active_buy = any(o.side_action == "buy" for o in self.active_orders_for_episode(episode_id))
        if meta["state"] == "open" and ledger.total_bought_qty == ZERO and not has_active_buy:
            meta["state"] = "cancelled_unfilled"
            meta["closed_at_utc"] = closed_at_utc
            meta["exit_reason"] = "unfilled_entry"
            self._persist_episode(episode_id)

    def _close_episode_if_flat(self, episode_id: str, closed_at_utc: str, exit_reason: str) -> None:
        ledger = self.episodes[episode_id]
        meta = self.episode_meta[episode_id]
        has_active_buy = any(o.side_action == "buy" for o in self.active_orders_for_episode(episode_id))
        if meta["state"] == "open" and ledger.open_quantity == ZERO and ledger.total_bought_qty > ZERO and not has_active_buy:
            meta["state"] = "closed"
            meta["closed_at_utc"] = closed_at_utc
            meta["exit_reason"] = exit_reason
            self.completed_episodes_count += 1
            if self.store is not None:
                self.store.increment_counter("completed_position_episodes", 1)
        self._persist_episode(episode_id)

    def on_book_arrival(self, book: OrderBookState, arrival_utc: str) -> list[dict[str, Any]]:
        """Attempt execution of due pending orders against book_state using conservative depth haircuts."""
        arr_dt = parse_utc(arrival_utc)
        if arr_dt is None:
            raise ValueError(f"Invalid arrival_utc: {arrival_utc!r}")

        events: list[dict[str, Any]] = []
        for order in list(self.orders.values()):
            if order.ticker != book.ticker or not order.is_active:
                continue
            due_dt = parse_utc(order.arrival_due_utc)
            exp_dt = parse_utc(order.expires_at_utc)
            assert due_dt is not None and exp_dt is not None

            if arr_dt < due_dt:
                continue

            if not book.is_usable or book.crossed_book:
                if arr_dt >= exp_dt:
                    order.state = "expired_partial" if order.filled_qty > ZERO else "expired_unusable_book"
                    order.updated_at_utc = arrival_utc
                    self._release_unused_reserve(order)
                    self._persist_order(order)
                    if order.side_action == "buy":
                        self._cancel_episode_if_unfilled(order.episode_id, arrival_utc)
                    events.append({"intent_id": order.intent_id, "event": order.state})
                continue

            levels = (
                book.asks_ascending(order.side)
                if order.side_action == "buy"
                else book.bids_descending(order.side)
            )
            if order.fee_accumulator is None:
                order.fee_accumulator = OrderFeeAccumulator(
                    balance_precision=self.balance_precision,
                    multiplier=self.fee_multiplier,
                )
            acc = order.fee_accumulator
            ledger = self.episodes[order.episode_id]
            remaining = order.remaining_qty
            filled_now = ZERO
            cash_spent_now = ZERO

            for price, raw_avail in levels:
                if remaining <= ZERO:
                    break
                if order.limit_price is not None:
                    if order.side_action == "buy" and price > order.limit_price:
                        break
                    if order.side_action == "sell" and price < order.limit_price:
                        break

                haircut_avail = (raw_avail * self.depth_haircut_fraction).quantize(
                    Decimal("0.01"), rounding=ROUND_FLOOR
                )
                if haircut_avail <= ZERO:
                    continue
                take = min(remaining, haircut_avail)
                if order.side_action == "buy":
                    fill = ledger.record_buy_fill(price=price, contracts=take, accumulator=acc)
                    debit = -fill.cash_delta
                    self.cash_balance_usd -= debit
                    cash_spent_now += debit
                    release = min(order.reserved_cash_usd, debit)
                    order.reserved_cash_usd -= release
                    self.reserved_cash_usd = max(ZERO, self.reserved_cash_usd - release)
                else:
                    fill = ledger.record_sell_fill(price=price, contracts=take, accumulator=acc)
                    self.cash_balance_usd += fill.cash_delta

                order.filled_qty += take
                remaining -= take
                filled_now += take
                self.fills_recorded_count += 1
                self.contracts_traded_count += take
                if self.store is not None:
                    self.store.increment_counter("fills_recorded", 1)
                    self.store.increment_counter("contracts_traded", int(take))
                order.fills.append(
                    {
                        "at_utc": arrival_utc,
                        "price": format(price, "f"),
                        "qty": format(take, "f"),
                        "cash_delta": format(fill.cash_delta, "f"),
                        "net_fee": format(fill.net_fee, "f"),
                    }
                )

            if order.side_action == "buy" and cash_spent_now > ZERO:
                order.spent_cash_usd += cash_spent_now

            order.updated_at_utc = arrival_utc
            if order.remaining_qty <= ZERO:
                order.state = "filled"
                self._release_unused_reserve(order)
            elif arr_dt >= exp_dt:
                order.state = "expired_partial" if order.filled_qty > ZERO else "expired_unfilled"
                self._release_unused_reserve(order)
            elif filled_now > ZERO:
                order.state = "partially_filled"

            self._persist_order(order)
            if order.side_action == "sell":
                exit_reason = self.episode_meta[order.episode_id].get("pending_exit_reason") or order.reason
                self._close_episode_if_flat(order.episode_id, arrival_utc, exit_reason)
            elif order.state == "expired_unfilled":
                self._cancel_episode_if_unfilled(order.episode_id, arrival_utc)
            else:
                self._persist_episode(order.episode_id)

            if filled_now > ZERO or order.state.startswith("expired"):
                events.append(
                    {
                        "intent_id": order.intent_id,
                        "state": order.state,
                        "filled_now": format(filled_now, "f"),
                    }
                )
        return events

    def settle_market(self, ticker: str, *, outcome_yes: bool, settled_at_utc: str) -> list[str]:
        """Cancel pending orders and settle any remaining open episode quantity at $1 / $0."""
        settled_ids: list[str] = []
        for order in self.orders.values():
            if order.ticker == ticker and order.is_active:
                order.state = "cancelled_at_settlement"
                order.updated_at_utc = settled_at_utc
                self._release_unused_reserve(order)
                self._persist_order(order)

        for ep_id, ledger in self.episodes.items():
            meta = self.episode_meta[ep_id]
            if ledger.ticker == ticker and meta["state"] == "open":
                if ledger.open_quantity > ZERO:
                    payout = ledger.record_settlement(outcome_yes)
                    self.cash_balance_usd += payout
                    self._close_episode_if_flat(ep_id, settled_at_utc, "market_settlement")
                    settled_ids.append(ep_id)
                elif ledger.total_bought_qty == ZERO:
                    meta["state"] = "cancelled_unfilled"
                    meta["closed_at_utc"] = settled_at_utc
                    meta["exit_reason"] = "unfilled_entry"
                    self._persist_episode(ep_id)
        return settled_ids
