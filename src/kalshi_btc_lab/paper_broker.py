"""Conservative paper broker with atomic persistence, fee-inclusive bounds, depth tracking, and restart recovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, ROUND_FLOOR
import logging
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
    validate_precision,
    validate_price,
    validate_quantity,
)
from .orderbook import OrderBookState
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso

logger = logging.getLogger(__name__)


@dataclass
class PaperOrderIntent:
    """Idempotent paper order intent with arrival delay, time-in-force, fee-inclusive guards, and consumed-depth state."""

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
    max_net_cost_per_contract: Decimal | None = None
    min_net_proceeds_per_contract: Decimal | None = None
    time_in_force: str = "gtc"
    market_close_utc: str | None = None
    filled_qty: Decimal = ZERO
    reserved_cash_usd: Decimal = ZERO
    spent_cash_usd: Decimal = ZERO
    received_cash_usd: Decimal = ZERO
    state: str = "pending"
    updated_at_utc: str = ""
    fills: list[dict[str, Any]] = field(default_factory=list)
    fee_accumulator: OrderFeeAccumulator | None = field(default=None, repr=False)
    fee_terms_explicit: bool = field(default=True, repr=False)
    legacy_fee_carry: Decimal = field(default=ZERO, repr=False)
    legacy_balance_precision: Decimal | None = field(default=None, repr=False)
    haircut_consumed_by_price: dict[Decimal, Decimal] = field(default_factory=dict, repr=False)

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
                "received_cash_usd": format(self.received_cash_usd, "f"),
                "max_net_cost_per_contract": (
                    format(self.max_net_cost_per_contract, "f")
                    if self.max_net_cost_per_contract is not None
                    else None
                ),
                "min_net_proceeds_per_contract": (
                    format(self.min_net_proceeds_per_contract, "f")
                    if self.min_net_proceeds_per_contract is not None
                    else None
                ),
                "time_in_force": self.time_in_force,
                "market_close_utc": self.market_close_utc,
                "expires_at_utc": self.expires_at_utc,
                "fills": self.fills,
                "fee_multiplier": (
                    format(self.fee_accumulator.multiplier, "f")
                    if (self.fee_accumulator is not None and self.fee_terms_explicit)
                    else None
                ),
                "balance_precision": (
                    format(self.fee_accumulator.balance_precision, "f")
                    if self.fee_accumulator is not None
                    else (
                        format(self.legacy_balance_precision, "f")
                        if self.legacy_balance_precision is not None
                        else None
                    )
                ),
                "fee_accumulator_carry": (
                    format(self.fee_accumulator.accumulator, "f")
                    if self.fee_accumulator is not None
                    else format(self.legacy_fee_carry, "f")
                ),
                "haircut_consumed_by_price": {
                    format(p, "f"): format(q, "f")
                    for p, q in self.haircut_consumed_by_price.items()
                },
            },
        }


class PaperBroker:
    """Simulated order/position state machine enforcing conservative execution rules and atomic transitions."""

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
        fee_terms_confirmed: bool = True,
        target_roi: object | None = DEFAULT_TARGET_ROI,
        spec_hash: str | None = None,
        store: OperationalStore | None = None,
        persist_to_store: bool = True,
    ) -> None:
        self.experiment_id = experiment_id
        self.spec_hash = spec_hash
        self.initial_cash_usd = validate_quantity(initial_cash_usd)
        self.cash_balance_usd = self.initial_cash_usd
        self.reserved_cash_usd = ZERO
        self.execution_latency_ms = int(execution_latency_ms)
        self.order_timeout_ms = int(order_timeout_ms)
        self.depth_haircut_fraction = validate_quantity(depth_haircut_fraction)
        if not ZERO < self.depth_haircut_fraction <= ONE:
            raise ValueError("depth_haircut_fraction must be in (0, 1]")
        self.balance_precision = validate_precision(balance_precision)
        self.fee_multiplier = validate_quantity(fee_multiplier)
        self.fee_terms_confirmed = bool(fee_terms_confirmed)
        self.target_roi = validate_quantity(target_roi) if target_roi is not None else None
        self.store = store if persist_to_store else None

        self.orders: dict[str, PaperOrderIntent] = {}
        self._active_order_ids: set[str] = set()
        self.episodes: dict[str, PositionEpisodeLedger] = {}
        self.episode_meta: dict[str, dict[str, Any]] = {}

        # Separate non-inflated statistical counters
        self.orders_submitted_count = 0
        self.fills_recorded_count = 0
        self.contracts_traded_count = Decimal("0")
        self.completed_episodes_count = 0

        if self.store is not None and hasattr(self.store, "get_experiment_paper_state"):
            self._rehydrate_from_store()

    def _episode_storage_dict(self, episode_id: str) -> dict[str, Any]:
        ledger = self.episodes[episode_id]
        meta = self.episode_meta[episode_id]
        return {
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
                "spec_hash": meta.get("spec_hash"),
                "completion_ordinal": meta.get("completion_ordinal"),
                "fee_multiplier": (
                    format(ledger.fee_multiplier, "f")
                    if meta.get("fee_terms_explicit", True)
                    else None
                ),
                "fee_terms_explicit": bool(meta.get("fee_terms_explicit", True)),
                "balance_precision": format(ledger.balance_precision, "f"),
                "total_bought_qty": format(ledger.total_bought_qty, "f"),
                "total_sold_qty": format(ledger.total_sold_qty, "f"),
                "buy_fill_count": ledger.buy_fill_count,
                "sell_fill_count": ledger.sell_fill_count,
                "pending_exit_reason": meta.get("pending_exit_reason"),
                "history": ledger.history,
            },
        }

    def reload_from_store(self) -> None:
        """Reset all in-memory state and rehydrate from durable SQLite so rolled-back transitions leave zero divergence."""
        self.cash_balance_usd = self.initial_cash_usd
        self.reserved_cash_usd = ZERO
        self.orders.clear()
        self._active_order_ids.clear()
        self.episodes.clear()
        self.episode_meta.clear()
        self.orders_submitted_count = 0
        self.fills_recorded_count = 0
        self.contracts_traded_count = Decimal("0")
        self.completed_episodes_count = 0
        if self.store is not None and hasattr(self.store, "get_experiment_paper_state"):
            self._rehydrate_from_store()

    def _commit_transition(
        self,
        *,
        orders: list[PaperOrderIntent] | None = None,
        episode_ids: list[str] | None = None,
        orders_submitted_delta: int = 0,
        fills_recorded_delta: int = 0,
        contracts_hundredths_delta: int = 0,
        completed_episodes_delta: int = 0,
        assign_completion_ordinal: bool = False,
    ) -> None:
        if orders:
            for o in orders:
                if o.is_active:
                    self._active_order_ids.add(o.intent_id)
                else:
                    self._active_order_ids.discard(o.intent_id)
        if self.store is None:
            return
        ord_dicts = [o.to_storage_dict() for o in (orders or ())]
        ep_dicts = [self._episode_storage_dict(eid) for eid in (episode_ids or ())]
        try:
            if hasattr(self.store, "commit_paper_transition"):
                assigned_ord = self.store.commit_paper_transition(
                    orders=ord_dicts,
                    episodes=ep_dicts,
                    orders_submitted_delta=orders_submitted_delta,
                    fills_recorded_delta=fills_recorded_delta,
                    contracts_hundredths_delta=contracts_hundredths_delta,
                    completed_episodes_delta=completed_episodes_delta,
                    assign_completion_ordinal_for_experiment=(
                        self.experiment_id if assign_completion_ordinal else None
                    ),
                )
                if assigned_ord is not None and episode_ids:
                    for eid in episode_ids:
                        if self.episode_meta[eid]["state"] == "closed" and self.episode_meta[eid].get("completion_ordinal") is None:
                            self.episode_meta[eid]["completion_ordinal"] = assigned_ord
            else:  # pragma: no cover - fallback for lightweight mocks
                for od in ord_dicts:
                    self.store.upsert_paper_order(od)
                for ed in ep_dicts:
                    self.store.upsert_paper_episode(ed)
        except Exception:
            self.reload_from_store()
            raise

    def _rehydrate_from_store(self) -> None:
        """Restore persisted episodes and active orders, reconciling any torn legacy transitions."""
        assert self.store is not None
        state = self.store.get_experiment_paper_state(self.experiment_id)
        for ep_row in state.get("episodes", ()):
            ep_id = str(ep_row["episode_id"])
            details = ep_row.get("details") or {}
            comm = to_decimal(ep_row["committed_cash_usd"])
            real = to_decimal(ep_row["realized_net_proceeds_usd"])
            open_q = to_decimal(ep_row["open_quantity"])
            fees = to_decimal(ep_row["total_fees_usd"])
            hist = list(details.get("history") or [])
            bought_from_hist = sum(
                (to_decimal(h["contracts"]) for h in hist if h.get("action") == "buy" and h.get("contracts")),
                ZERO,
            )
            sold_from_hist = sum(
                (to_decimal(h["contracts"]) for h in hist if h.get("action") == "sell" and h.get("contracts")),
                ZERO,
            )
            if details.get("total_bought_qty") is not None:
                total_bought = to_decimal(details["total_bought_qty"])
            elif hist:
                total_bought = bought_from_hist
            else:
                total_bought = open_q + sold_from_hist
            total_sold = (
                to_decimal(details["total_sold_qty"])
                if details.get("total_sold_qty") is not None
                else sold_from_hist
            )
            ep_prec = (
                to_decimal(details["balance_precision"])
                if details.get("balance_precision") is not None
                else self.balance_precision
            )
            ep_mult = (
                to_decimal(details["fee_multiplier"])
                if details.get("fee_multiplier") is not None
                else self.fee_multiplier
            )
            ledger = PositionEpisodeLedger(
                episode_id=ep_id,
                ticker=str(ep_row["ticker"]),
                side=str(ep_row["side"]),
                target_roi=self.target_roi,
                balance_precision=ep_prec,
                fee_multiplier=ep_mult,
                committed_cash_usd=comm,
                realized_net_proceeds_usd=real,
                open_quantity=open_q,
                total_bought_qty=total_bought,
                total_sold_qty=total_sold,
                total_fees_usd=fees,
                buy_fill_count=int(details.get("buy_fill_count") or 0),
                sell_fill_count=int(details.get("sell_fill_count") or 0),
                history=hist,
            )
            self.episodes[ep_id] = ledger
            self.episode_meta[ep_id] = {
                "state": str(ep_row["state"]),
                "opened_at_utc": str(ep_row["opened_at_utc"]),
                "closed_at_utc": ep_row.get("closed_at_utc"),
                "exit_reason": ep_row.get("exit_reason"),
                "spec_hash": details.get("spec_hash"),
                "completion_ordinal": details.get("completion_ordinal"),
                "pending_exit_reason": details.get("pending_exit_reason"),
                "fee_terms_explicit": (
                    details.get("fee_multiplier") is not None
                    and bool(details.get("fee_terms_explicit", True))
                ),
                "balance_precision_explicit": details.get("balance_precision") is not None,
            }
            if ep_row["state"] == "closed":
                self.completed_episodes_count += 1

        repaired_orders: list[PaperOrderIntent] = []
        repaired_episodes: set[str] = set()

        for ord_row in state.get("orders", ()):
            det = ord_row.get("details") or {}
            sub_utc = str(ord_row["submitted_at_utc"])
            sub_dt = parse_utc(sub_utc)
            exp_utc = det.get("expires_at_utc") or (
                utc_iso(sub_dt + timedelta(milliseconds=self.order_timeout_ms)) if sub_dt else sub_utc
            )
            res_c = to_decimal(det.get("reserved_cash_usd") or "0")
            req_q = to_decimal(ord_row["requested_qty"])
            fil_q = to_decimal(ord_row["filled_qty"])
            lim_p = to_decimal(ord_row["limit_price"]) if ord_row.get("limit_price") is not None else None
            ep_id_str = str(ord_row["episode_id"])
            side_act = str(ord_row["side_action"])
            raw_consumed = det.get("haircut_consumed_by_price")
            consumed_map = (
                {to_decimal(p): to_decimal(q) for p, q in raw_consumed.items()}
                if isinstance(raw_consumed, dict)
                else {}
            )
            ord_prec = (
                to_decimal(det["balance_precision"])
                if det.get("balance_precision") is not None
                else (
                    self.episodes[ep_id_str].balance_precision
                    if ep_id_str in self.episodes
                    else self.balance_precision
                )
            )
            legacy_carry = to_decimal(det.get("fee_accumulator_carry") or "0")
            recovered_mult: Decimal | None = None
            if det.get("fee_multiplier") is not None:
                recovered_mult = to_decimal(det["fee_multiplier"])
            elif ep_id_str in self.episode_meta and self.episode_meta[ep_id_str].get("fee_terms_explicit"):
                recovered_mult = self.episodes[ep_id_str].fee_multiplier

            acc: OrderFeeAccumulator | None = None
            fee_terms_explicit = recovered_mult is not None
            if recovered_mult is not None:
                acc = OrderFeeAccumulator(
                    balance_precision=ord_prec,
                    multiplier=recovered_mult,
                )
                acc.accumulator = legacy_carry
                if ep_id_str in self.episodes and not self.episode_meta[ep_id_str].get("fee_terms_explicit"):
                    self.episodes[ep_id_str].fee_multiplier = recovered_mult
                    self.episode_meta[ep_id_str]["fee_terms_explicit"] = True
                    repaired_episodes.add(ep_id_str)
            if (
                det.get("balance_precision") is not None
                and ep_id_str in self.episodes
                and not self.episode_meta[ep_id_str].get("balance_precision_explicit")
            ):
                self.episodes[ep_id_str].balance_precision = ord_prec
                self.episode_meta[ep_id_str]["balance_precision_explicit"] = True
                repaired_episodes.add(ep_id_str)

            intent = PaperOrderIntent(
                intent_id=str(ord_row["intent_id"]),
                experiment_id=str(ord_row["experiment_id"]),
                episode_id=ep_id_str,
                ticker=str(ord_row["ticker"]),
                side=str(ord_row["side"]),
                side_action=side_act,
                requested_qty=req_q,
                filled_qty=fil_q,
                limit_price=lim_p,
                max_net_cost_per_contract=(
                    to_decimal(det["max_net_cost_per_contract"])
                    if det.get("max_net_cost_per_contract") is not None
                    else None
                ),
                min_net_proceeds_per_contract=(
                    to_decimal(det["min_net_proceeds_per_contract"])
                    if det.get("min_net_proceeds_per_contract") is not None
                    else None
                ),
                time_in_force=str(det.get("time_in_force") or "gtc"),
                market_close_utc=det.get("market_close_utc"),
                reserved_cash_usd=res_c,
                spent_cash_usd=to_decimal(det.get("spent_cash_usd") or "0"),
                received_cash_usd=to_decimal(det.get("received_cash_usd") or "0"),
                state=str(ord_row["state"]),
                submitted_at_utc=sub_utc,
                arrival_due_utc=str(ord_row["arrival_due_utc"]),
                expires_at_utc=str(exp_utc),
                updated_at_utc=str(ord_row["updated_at_utc"]),
                reason=str(ord_row["reason"]),
                fills=list(det.get("fills") or []),
                fee_accumulator=acc,
                fee_terms_explicit=fee_terms_explicit,
                legacy_fee_carry=legacy_carry,
                legacy_balance_precision=(
                    ord_prec
                    if (
                        det.get("balance_precision") is not None
                        or (ep_id_str in self.episode_meta and self.episode_meta[ep_id_str].get("balance_precision_explicit"))
                    )
                    else None
                ),
                haircut_consumed_by_price=consumed_map,
            )

            # Legacy partial GTC orders without persisted consumed-depth map cannot safely resume against resting depth
            if intent.is_active and intent.filled_qty > ZERO and raw_consumed is None:
                intent.state = "expired_partial"
                intent.reserved_cash_usd = ZERO
                repaired_orders.append(intent)

            self.orders[intent.intent_id] = intent
            if intent.is_active:
                self._active_order_ids.add(intent.intent_id)

        # Reconcile any torn legacy order->episode transitions where fills were saved on paper_orders but missing on paper_episodes
        orders_by_ep: dict[str, list[PaperOrderIntent]] = {}
        for o in self.orders.values():
            orders_by_ep.setdefault(o.episode_id, []).append(o)

        for ep_id, ep_orders in orders_by_ep.items():
            ord_buy_qty = sum((o.filled_qty for o in ep_orders if o.side_action == "buy"), ZERO)
            ord_sell_qty = sum((o.filled_qty for o in ep_orders if o.side_action == "sell"), ZERO)
            if ord_buy_qty <= ZERO and ord_sell_qty <= ZERO:
                continue
            first_ord = ep_orders[0]
            if ep_id not in self.episodes:
                ordered_ep_ords = sorted(ep_orders, key=lambda x: x.submitted_at_utc)
                buy_ords = [o for o in ordered_ep_ords if o.side_action == "buy"] or ordered_ep_ords
                rec_prec = self.balance_precision
                has_exp_prec = False
                for bo in buy_ords:
                    if bo.legacy_balance_precision is not None:
                        rec_prec = bo.legacy_balance_precision
                        has_exp_prec = True
                        break
                rec_mult = self.fee_multiplier
                has_exp_mult = False
                for bo in buy_ords:
                    if bo.fee_terms_explicit and bo.fee_accumulator is not None:
                        rec_mult = bo.fee_accumulator.multiplier
                        has_exp_mult = True
                        break
                self.episodes[ep_id] = PositionEpisodeLedger(
                    episode_id=ep_id,
                    ticker=first_ord.ticker,
                    side=first_ord.side,
                    target_roi=self.target_roi,
                    balance_precision=rec_prec,
                    fee_multiplier=rec_mult,
                )
                self.episode_meta[ep_id] = {
                    "state": "open",
                    "opened_at_utc": first_ord.submitted_at_utc,
                    "closed_at_utc": None,
                    "exit_reason": None,
                    "spec_hash": None,
                    "completion_ordinal": None,
                    "fee_terms_explicit": has_exp_mult,
                    "balance_precision_explicit": has_exp_prec,
                }
            ledger = self.episodes[ep_id]
            if ord_buy_qty > ledger.total_bought_qty or ord_sell_qty > ledger.total_sold_qty:
                # Reconstruct exact ledger state from persisted order fills
                comm_sum = ZERO
                real_sum = ZERO
                fee_sum = ZERO
                b_cnt = 0
                s_cnt = 0
                new_hist: list[dict[str, Any]] = []
                for o in sorted(ep_orders, key=lambda x: x.submitted_at_utc):
                    for fl in o.fills:
                        f_qty = to_decimal(fl["qty"])
                        f_cd = to_decimal(fl["cash_delta"])
                        f_fee = to_decimal(fl.get("net_fee") or "0")
                        fee_sum += f_fee
                        if o.side_action == "buy":
                            comm_sum += -f_cd
                            b_cnt += 1
                        else:
                            real_sum += f_cd
                            s_cnt += 1
                        new_hist.append(
                            {
                                "action": o.side_action,
                                "price": fl["price"],
                                "contracts": fl["qty"],
                                "cash_delta": fl["cash_delta"],
                                "net_fee": fl.get("net_fee", "0"),
                            }
                        )
                # Preserve any settlement payout already recorded on the episode
                for h_old in ledger.history:
                    if h_old.get("action") == "settlement":
                        real_sum += to_decimal(h_old.get("cash_delta") or "0")
                        new_hist.append(h_old)
                has_settlement = any(h.get("action") == "settlement" for h in new_hist)
                ledger.committed_cash_usd = comm_sum
                ledger.realized_net_proceeds_usd = real_sum
                ledger.total_bought_qty = ord_buy_qty
                ledger.total_sold_qty = ord_sell_qty
                ledger.open_quantity = ZERO if has_settlement else max(ZERO, ord_buy_qty - ord_sell_qty)
                ledger.total_fees_usd = fee_sum
                ledger.buy_fill_count = b_cnt
                ledger.sell_fill_count = s_cnt
                ledger.history = new_hist
                if ledger.open_quantity == ZERO and ledger.total_bought_qty > ZERO:
                    self.episode_meta[ep_id]["state"] = "closed"
                    self.episode_meta[ep_id]["closed_at_utc"] = (
                        self.episode_meta[ep_id].get("closed_at_utc") or first_ord.updated_at_utc
                    )
                    self.episode_meta[ep_id]["exit_reason"] = (
                        self.episode_meta[ep_id].get("exit_reason") or ep_orders[-1].reason
                    )
                repaired_episodes.add(ep_id)

        # Propagate recovered parent episode fee/precision terms onto any sibling legacy orders (e.g. pending exits without explicit terms)
        repaired_by_id: dict[str, PaperOrderIntent] = {o.intent_id: o for o in repaired_orders}
        for ep_id, ep_orders in orders_by_ep.items():
            if ep_id not in self.episodes:
                continue
            ledger = self.episodes[ep_id]
            ep_meta = self.episode_meta[ep_id]
            for o in ep_orders:
                mutated = False
                if o.legacy_balance_precision is None and ep_meta.get("balance_precision_explicit"):
                    o.legacy_balance_precision = ledger.balance_precision
                    if o.fee_accumulator is not None:
                        re_acc = OrderFeeAccumulator(
                            balance_precision=ledger.balance_precision,
                            multiplier=o.fee_accumulator.multiplier,
                        )
                        re_acc.accumulator = o.fee_accumulator.accumulator
                        o.fee_accumulator = re_acc
                    mutated = True
                if not o.fee_terms_explicit and ep_meta.get("fee_terms_explicit"):
                    eff_prec = o.legacy_balance_precision or ledger.balance_precision
                    re_acc = OrderFeeAccumulator(
                        balance_precision=eff_prec,
                        multiplier=ledger.fee_multiplier,
                    )
                    re_acc.accumulator = o.legacy_fee_carry
                    o.fee_accumulator = re_acc
                    o.fee_terms_explicit = True
                    mutated = True
                if mutated:
                    repaired_by_id[o.intent_id] = o
        repaired_orders = list(repaired_by_id.values())

        if repaired_orders or repaired_episodes:
            self._commit_transition(
                orders=repaired_orders,
                episode_ids=sorted(repaired_episodes),
            )

        cash = self.initial_cash_usd
        for ledger in self.episodes.values():
            cash = cash - ledger.committed_cash_usd + ledger.realized_net_proceeds_usd
        reserved = sum((self.orders[oid].reserved_cash_usd for oid in self._active_order_ids), ZERO)
        if cash < ZERO:
            logger.warning(
                "Rehydrated paper cash balance for %s is negative (%s); preserving true ledger value",
                self.experiment_id,
                cash,
            )
        self.cash_balance_usd = cash
        self.reserved_cash_usd = reserved

    @property
    def available_cash_usd(self) -> Decimal:
        return self.cash_balance_usd - self.reserved_cash_usd

    def set_fee_multiplier(self, multiplier: object) -> None:
        """Confirm and update default fee_multiplier for new submissions and any legacy unconfirmed open episode/order."""
        mult_dec = validate_quantity(multiplier)
        prev_mult = self.fee_multiplier
        prev_confirmed = self.fee_terms_confirmed
        self.fee_multiplier = mult_dec
        self.fee_terms_confirmed = True
        try:
            reconciled_ep_set: set[str] = set()
            for ep_id, ledger in self.episodes.items():
                meta = self.episode_meta.get(ep_id) or {}
                if meta.get("state") == "open" and not meta.get("fee_terms_explicit"):
                    ledger.fee_multiplier = mult_dec
                    meta["fee_terms_explicit"] = True
                    reconciled_ep_set.add(ep_id)
            reconciled_orders: list[PaperOrderIntent] = []
            for oid in list(self._active_order_ids):
                order = self.orders.get(oid)
                if order is not None and order.is_active and not order.fee_terms_explicit:
                    ep_has_exp = (
                        order.episode_id in self.episodes
                        and bool(self.episode_meta.get(order.episode_id, {}).get("fee_terms_explicit"))
                    )
                    eff_mult = (
                        self.episodes[order.episode_id].fee_multiplier
                        if ep_has_exp
                        else mult_dec
                    )
                    prec = order.legacy_balance_precision or (
                        self.episodes[order.episode_id].balance_precision
                        if order.episode_id in self.episodes
                        else self.balance_precision
                    )
                    acc = OrderFeeAccumulator(balance_precision=prec, multiplier=eff_mult)
                    acc.accumulator = order.legacy_fee_carry
                    if order.side_action == "buy":
                        worst_p = order.limit_price if order.limit_price is not None else ONE
                        trial_acc = OrderFeeAccumulator(balance_precision=prec, multiplier=eff_mult)
                        trial_acc.accumulator = order.legacy_fee_carry
                        req_reserve = -trial_acc.apply_fill(
                            side_action="buy",
                            price=worst_p,
                            contracts=order.remaining_qty,
                            is_taker=True,
                        ).cash_delta
                        delta_res = req_reserve - order.reserved_cash_usd
                        if delta_res > self.available_cash_usd:
                            order.state = "rejected_insufficient_cash" if order.filled_qty == ZERO else "expired_partial"
                            self._release_unused_reserve(order)
                            self._active_order_ids.discard(oid)
                            if self._apply_episode_unfilled_check(
                                order.episode_id,
                                order.updated_at_utc or order.submitted_at_utc,
                            ):
                                reconciled_ep_set.add(order.episode_id)
                            reconciled_orders.append(order)
                            continue
                        self.reserved_cash_usd = max(ZERO, self.reserved_cash_usd + delta_res)
                        order.reserved_cash_usd = req_reserve
                    order.fee_accumulator = acc
                    order.fee_terms_explicit = True
                    reconciled_orders.append(order)
            if reconciled_ep_set or reconciled_orders:
                self._commit_transition(orders=reconciled_orders, episode_ids=sorted(reconciled_ep_set))
        except Exception:
            self.fee_multiplier = prev_mult
            self.fee_terms_confirmed = prev_confirmed
            raise

    @property
    def has_active_orders(self) -> bool:
        return len(self._active_order_ids) > 0

    def active_orders_for_episode(self, episode_id: str) -> list[PaperOrderIntent]:
        out: list[PaperOrderIntent] = []
        for oid in list(self._active_order_ids):
            o = self.orders.get(oid)
            if o is None or not o.is_active:
                self._active_order_ids.discard(oid)
                continue
            if o.episode_id == episode_id:
                out.append(o)
        return out

    def open_episode_for_ticker(self, ticker: str) -> PositionEpisodeLedger | None:
        for ep_id, ledger in self.episodes.items():
            meta = self.episode_meta[ep_id]
            if ledger.ticker == ticker and meta["state"] == "open":
                return ledger
        return None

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
        max_net_cost_per_contract: object | None = None,
        min_net_proceeds_per_contract: object | None = None,
        time_in_force: str = "gtc",
        market_close_utc: str | None = None,
        spec_hash: str | None = None,
    ) -> PaperOrderIntent:
        """Register an idempotent buy/sell order intent with atomic cash/position reservation and close-time guard."""
        if intent_id in self.orders:
            return self.orders[intent_id]

        if side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
        if side_action not in ("buy", "sell"):
            raise ValueError(f"side_action must be 'buy' or 'sell', got {side_action!r}")
        if time_in_force not in ("gtc", "ioc"):
            raise ValueError(f"time_in_force must be 'gtc' or 'ioc', got {time_in_force!r}")

        qty = validate_quantity(quantity)
        if qty <= ZERO:
            raise ValueError("Order quantity must be positive")
        lim = validate_price(limit_price) if limit_price is not None else None
        max_net_c = validate_quantity(max_net_cost_per_contract) if max_net_cost_per_contract is not None else None
        min_net_p = (
            validate_quantity(min_net_proceeds_per_contract)
            if min_net_proceeds_per_contract is not None
            else None
        )

        sub_dt = parse_utc(submitted_at_utc)
        if sub_dt is None:
            raise ValueError(f"Invalid submitted_at_utc: {submitted_at_utc!r}")
        arrival_dt = sub_dt + timedelta(milliseconds=self.execution_latency_ms)
        expires_dt = sub_dt + timedelta(milliseconds=self.order_timeout_ms)

        if market_close_utc is not None:
            close_dt = parse_utc(market_close_utc)
            if close_dt is not None and arrival_dt >= close_dt:
                raise ValueError(
                    f"Order arrival ({utc_iso(arrival_dt)}) would occur at or after market close ({market_close_utc})"
                )

        if any(o.side_action == side_action for o in self.active_orders_for_episode(episode_id)):
            raise ValueError(f"Active unacknowledged {side_action} order already pending for episode {episode_id}")

        reserve = ZERO
        ord_acc: OrderFeeAccumulator | None = None
        ord_fee_explicit = self.fee_terms_confirmed
        ord_legacy_prec: Decimal | None = self.balance_precision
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
                    "spec_hash": spec_hash or self.spec_hash,
                    "completion_ordinal": None,
                    "target_exit_reason_hint": reason,
                    "fee_terms_explicit": self.fee_terms_confirmed,
                    "balance_precision_explicit": True,
                }
            if self.fee_terms_confirmed:
                ord_acc = OrderFeeAccumulator(
                    balance_precision=self.balance_precision,
                    multiplier=self.fee_multiplier,
                )
        else:
            if episode_id not in self.episodes:
                raise ValueError(f"Unknown episode for sell intent: {episode_id}")
            ledger = self.episodes[episode_id]
            ep_meta = self.episode_meta[episode_id]
            pending_sell = sum(
                (o.remaining_qty for o in self.active_orders_for_episode(episode_id) if o.side_action == "sell"),
                ZERO,
            )
            if qty + pending_sell > ledger.open_quantity:
                raise ValueError("Requested sell exceeds open unencumbered position quantity")
            ep_meta["pending_exit_reason"] = reason
            ord_legacy_prec = ledger.balance_precision
            if ep_meta.get("fee_terms_explicit", True):
                ord_fee_explicit = True
                ord_acc = OrderFeeAccumulator(
                    balance_precision=ledger.balance_precision,
                    multiplier=ledger.fee_multiplier,
                )
            elif self.fee_terms_confirmed:
                ord_fee_explicit = True
                ord_acc = OrderFeeAccumulator(
                    balance_precision=ledger.balance_precision,
                    multiplier=self.fee_multiplier,
                )
            else:
                ord_fee_explicit = False
                ord_acc = None

        intent = PaperOrderIntent(
            intent_id=intent_id,
            experiment_id=self.experiment_id,
            episode_id=episode_id,
            ticker=ticker,
            side=side,
            side_action=side_action,
            requested_qty=qty,
            limit_price=lim,
            max_net_cost_per_contract=max_net_c,
            min_net_proceeds_per_contract=min_net_p,
            time_in_force=time_in_force,
            market_close_utc=market_close_utc,
            reserved_cash_usd=reserve,
            submitted_at_utc=submitted_at_utc,
            arrival_due_utc=utc_iso(arrival_dt),
            expires_at_utc=utc_iso(expires_dt),
            updated_at_utc=submitted_at_utc,
            reason=reason,
            fee_accumulator=ord_acc,
            fee_terms_explicit=ord_fee_explicit,
            legacy_balance_precision=ord_legacy_prec,
        )
        self.orders[intent_id] = intent
        self._active_order_ids.add(intent_id)
        self.orders_submitted_count += 1
        self._commit_transition(
            orders=[intent],
            episode_ids=[episode_id],
            orders_submitted_delta=1,
        )
        return intent

    def _release_unused_reserve(self, order: PaperOrderIntent) -> None:
        if order.reserved_cash_usd > ZERO:
            self.reserved_cash_usd = max(ZERO, self.reserved_cash_usd - order.reserved_cash_usd)
            order.reserved_cash_usd = ZERO

    def _apply_episode_unfilled_check(self, episode_id: str, closed_at_utc: str) -> bool:
        ledger = self.episodes.get(episode_id)
        meta = self.episode_meta.get(episode_id)
        if ledger is None or meta is None:
            return False
        has_active_buy = any(o.side_action == "buy" for o in self.active_orders_for_episode(episode_id))
        if meta["state"] == "open" and ledger.total_bought_qty == ZERO and not has_active_buy:
            meta["state"] = "cancelled_unfilled"
            meta["closed_at_utc"] = closed_at_utc
            meta["exit_reason"] = "unfilled_entry"
            return True
        return False

    def _apply_episode_flat_close_check(self, episode_id: str, closed_at_utc: str, exit_reason: str) -> bool:
        ledger = self.episodes[episode_id]
        meta = self.episode_meta[episode_id]
        has_active_buy = any(o.side_action == "buy" for o in self.active_orders_for_episode(episode_id))
        if meta["state"] == "open" and ledger.open_quantity == ZERO and ledger.total_bought_qty > ZERO and not has_active_buy:
            meta["state"] = "closed"
            meta["closed_at_utc"] = closed_at_utc
            meta["exit_reason"] = exit_reason
            self.completed_episodes_count += 1
            return True
        return False

    def cancel_unobserved_ioc(self, now_utc: str) -> None:
        """Release simulated reservations when no continuous book proves arrival."""
        for oid in list(self._active_order_ids):
            order = self.orders[oid]
            if not order.is_active or order.time_in_force != "ioc":
                continue
            order.state = "cancelled_unobserved"
            order.updated_at_utc = now_utc
            self._release_unused_reserve(order)
            self._active_order_ids.discard(oid)
            if order.side_action == "buy" and self._apply_episode_unfilled_check(order.episode_id, now_utc):
                self.episode_meta[order.episode_id]["exit_reason"] = "unobserved_entry"
            self._commit_transition(orders=[order], episode_ids=[order.episode_id])

    def expire_stale_orders(self, now_utc: str) -> list[dict[str, Any]]:
        """Enforce expiry and close-time cutoffs even during periods of order-book silence."""
        if not self._active_order_ids:
            return []
        now_dt = parse_utc(now_utc)
        if now_dt is None:
            return []
        events: list[dict[str, Any]] = []
        for oid in list(self._active_order_ids):
            order = self.orders.get(oid)
            if order is None or not order.is_active:
                self._active_order_ids.discard(oid)
                continue
            exp_dt = parse_utc(order.expires_at_utc)
            close_dt = parse_utc(order.market_close_utc) if order.market_close_utc else None
            if close_dt is not None and now_dt >= close_dt:
                order.state = "cancelled_at_close"
            elif exp_dt is not None and now_dt >= exp_dt:
                order.state = "expired_partial" if order.filled_qty > ZERO else "expired_unfilled"
            else:
                continue
            order.updated_at_utc = now_utc
            self._release_unused_reserve(order)
            self._active_order_ids.discard(oid)
            ep_changed = False
            if order.side_action == "buy":
                ep_changed = self._apply_episode_unfilled_check(order.episode_id, now_utc)
            self._commit_transition(
                orders=[order],
                episode_ids=[order.episode_id] if ep_changed else [],
            )
            events.append({"intent_id": order.intent_id, "state": order.state, "filled_now": "0"})
        return events

    def _cap_take_by_fee_inclusive_bound(
        self,
        *,
        order: PaperOrderIntent,
        acc: OrderFeeAccumulator,
        price: Decimal,
        cand_take: Decimal,
        cash_spent_now: Decimal,
        cash_received_now: Decimal,
    ) -> Decimal:
        """Return max sub-quantity in [0, cand_take] respecting order's fee-inclusive cost/proceeds hurdle."""
        if order.side_action == "buy" and order.max_net_cost_per_contract is None:
            return cand_take
        if order.side_action == "sell" and order.min_net_proceeds_per_contract is None:
            return cand_take

        def satisfies(q_test: Decimal) -> bool:
            if q_test <= ZERO:
                return True
            trial = OrderFeeAccumulator(
                balance_precision=acc.balance_precision,
                multiplier=acc.multiplier,
                taker_coeff=acc.taker_coeff,
            )
            trial.accumulator = acc.accumulator
            fl = trial.apply_fill(side_action=order.side_action, price=price, contracts=q_test, is_taker=True)
            proj_qty = order.filled_qty + q_test
            if order.side_action == "buy":
                assert order.max_net_cost_per_contract is not None
                proj_cost = order.spent_cash_usd + cash_spent_now + (-fl.cash_delta)
                return proj_cost <= order.max_net_cost_per_contract * proj_qty
            assert order.min_net_proceeds_per_contract is not None
            proj_proc = order.received_cash_usd + cash_received_now + fl.cash_delta
            return proj_proc > order.min_net_proceeds_per_contract * proj_qty

        if satisfies(cand_take):
            return cand_take

        step = Decimal("0.01")
        total_steps = int((cand_take / step).to_integral_value(rounding=ROUND_FLOOR))
        if total_steps <= 0:
            return ZERO

        # Discrete cent/subpenny fee rounding makes satisfies(q) locally non-monotonic, so binary search can miss valid fills.
        # Compute a provable mathematical upper bound on feasible steps, then scan strictly downward so the first hit is exact max!
        upper_step = total_steps
        if total_steps > 5000:
            raw_fee_unit = acc.multiplier * acc.taker_coeff * price * (ONE - price)
            margin_slack = max(ZERO, acc.accumulator) + Decimal("3") * acc.balance_precision
            if order.side_action == "buy":
                assert order.max_net_cost_per_contract is not None
                raw_unit = price + raw_fee_unit
                denom = raw_unit - order.max_net_cost_per_contract
                if denom > ZERO:
                    num = (
                        order.max_net_cost_per_contract * order.filled_qty
                        - (order.spent_cash_usd + cash_spent_now)
                        + margin_slack
                    )
                    if num <= ZERO:
                        return ZERO
                    math_cap = int((num / denom / step).to_integral_value(rounding=ROUND_FLOOR)) + 10
                    upper_step = min(total_steps, max(0, math_cap))
            else:
                assert order.min_net_proceeds_per_contract is not None
                raw_unit = price - raw_fee_unit
                denom = order.min_net_proceeds_per_contract - raw_unit
                if denom > ZERO:
                    num = (
                        (order.received_cash_usd + cash_received_now)
                        - order.min_net_proceeds_per_contract * order.filled_qty
                        + margin_slack
                    )
                    if num <= ZERO:
                        return ZERO
                    math_cap = int((num / denom / step).to_integral_value(rounding=ROUND_FLOOR)) + 10
                    upper_step = min(total_steps, max(0, math_cap))

        for m in range(upper_step, 0, -1):
            q_cand = Decimal(m) * step
            if satisfies(q_cand):
                return q_cand
        return ZERO

    def on_book_arrival(self, book: OrderBookState, arrival_utc: str) -> list[dict[str, Any]]:
        """Attempt execution of due pending orders enforcing close-time, pre-fill expiry, IOC, fee bounds, and atomic commits."""
        arr_dt = parse_utc(arrival_utc)
        if arr_dt is None:
            raise ValueError(f"Invalid arrival_utc: {arrival_utc!r}")
        if not self._active_order_ids:
            return []

        events: list[dict[str, Any]] = []
        for oid in list(self._active_order_ids):
            order = self.orders.get(oid)
            if order is None or not order.is_active:
                self._active_order_ids.discard(oid)
                continue
            if order.ticker != book.ticker:
                continue
            due_dt = parse_utc(order.arrival_due_utc)
            exp_dt = parse_utc(order.expires_at_utc)
            close_dt = parse_utc(order.market_close_utc) if order.market_close_utc else None
            assert due_dt is not None and exp_dt is not None

            # 1. Hard market close-time guard before any fill
            if close_dt is not None and arr_dt >= close_dt:
                order.state = "cancelled_at_close"
                order.updated_at_utc = arrival_utc
                self._release_unused_reserve(order)
                self._active_order_ids.discard(oid)
                ep_changed = self._apply_episode_unfilled_check(order.episode_id, arrival_utc) if order.side_action == "buy" else False
                self._commit_transition(orders=[order], episode_ids=[order.episode_id] if ep_changed else [])
                events.append({"intent_id": order.intent_id, "state": order.state, "filled_now": "0"})
                continue

            # 2. Hard pre-fill expiry check
            if arr_dt >= exp_dt:
                if order.filled_qty > ZERO:
                    order.state = "expired_partial"
                elif not book.is_usable or book.crossed_book:
                    order.state = "expired_unusable_book"
                else:
                    order.state = "expired_unfilled"
                order.updated_at_utc = arrival_utc
                self._release_unused_reserve(order)
                self._active_order_ids.discard(oid)
                ep_changed = self._apply_episode_unfilled_check(order.episode_id, arrival_utc) if order.side_action == "buy" else False
                self._commit_transition(orders=[order], episode_ids=[order.episode_id] if ep_changed else [])
                events.append({"intent_id": order.intent_id, "event": order.state, "state": order.state, "filled_now": "0"})
                continue

            if arr_dt < due_dt:
                continue

            if not order.fee_terms_explicit and not self.fee_terms_confirmed:
                continue

            if not book.is_usable or book.crossed_book:
                continue

            levels = (
                book.asks_ascending(order.side)
                if order.side_action == "buy"
                else book.bids_descending(order.side)
            )
            level_prices = {p for p, _ in levels}
            consumed_mutated = False
            for stale_p in list(order.haircut_consumed_by_price.keys()):
                if stale_p not in level_prices:
                    order.haircut_consumed_by_price.pop(stale_p, None)
                    consumed_mutated = True

            if order.fee_accumulator is None:
                prec = order.legacy_balance_precision or self.balance_precision
                order.fee_accumulator = OrderFeeAccumulator(
                    balance_precision=prec,
                    multiplier=self.fee_multiplier,
                )
                order.fee_accumulator.accumulator = order.legacy_fee_carry
                order.fee_terms_explicit = True
            acc = order.fee_accumulator
            ledger = self.episodes[order.episode_id]
            remaining = order.remaining_qty
            filled_now = ZERO
            cash_spent_now = ZERO
            cash_received_now = ZERO
            fills_count_now = 0
            contracts_hundredths_now = 0

            for price, raw_avail in levels:
                if remaining <= ZERO:
                    break
                if order.limit_price is not None:
                    if order.side_action == "buy" and price > order.limit_price:
                        break
                    if order.side_action == "sell" and price < order.limit_price:
                        break

                total_haircut_cap = (raw_avail * self.depth_haircut_fraction).quantize(
                    Decimal("0.01"), rounding=ROUND_FLOOR
                )
                prev_consumed = order.haircut_consumed_by_price.get(price, ZERO)
                if total_haircut_cap < prev_consumed:
                    prev_consumed = total_haircut_cap
                    order.haircut_consumed_by_price[price] = prev_consumed
                    consumed_mutated = True
                avail_now = total_haircut_cap - prev_consumed
                if avail_now <= ZERO:
                    continue

                cand_take = min(remaining, avail_now)
                take = self._cap_take_by_fee_inclusive_bound(
                    order=order,
                    acc=acc,
                    price=price,
                    cand_take=cand_take,
                    cash_spent_now=cash_spent_now,
                    cash_received_now=cash_received_now,
                )
                if take <= ZERO:
                    break

                if order.side_action == "buy":
                    trial_cash_acc = OrderFeeAccumulator(
                        balance_precision=acc.balance_precision,
                        multiplier=acc.multiplier,
                        taker_coeff=acc.taker_coeff,
                    )
                    trial_cash_acc.accumulator = acc.accumulator
                    proj_debit = -trial_cash_acc.apply_fill(
                        side_action="buy",
                        price=price,
                        contracts=take,
                        is_taker=True,
                    ).cash_delta
                    max_spendable_now = self.available_cash_usd + order.reserved_cash_usd
                    if proj_debit > max_spendable_now:
                        break
                    order.haircut_consumed_by_price[price] = prev_consumed + take
                    fill = ledger.record_buy_fill(price=price, contracts=take, accumulator=acc)
                    debit = -fill.cash_delta
                    self.cash_balance_usd -= debit
                    cash_spent_now += debit
                    release = min(order.reserved_cash_usd, debit)
                    order.reserved_cash_usd -= release
                    self.reserved_cash_usd = max(ZERO, self.reserved_cash_usd - release)
                else:
                    order.haircut_consumed_by_price[price] = prev_consumed + take
                    fill = ledger.record_sell_fill(price=price, contracts=take, accumulator=acc)
                    self.cash_balance_usd += fill.cash_delta
                    cash_received_now += fill.cash_delta

                order.filled_qty += take
                remaining -= take
                filled_now += take
                fills_count_now += 1
                contracts_hundredths_now += int((take * Decimal("100")).to_integral_value(rounding=ROUND_FLOOR))
                self.fills_recorded_count += 1
                self.contracts_traded_count += take
                order.fills.append(
                    {
                        "at_utc": arrival_utc,
                        "price": format(price, "f"),
                        "qty": format(take, "f"),
                        "cash_delta": format(fill.cash_delta, "f"),
                        "net_fee": format(fill.net_fee, "f"),
                    }
                )
                if take < cand_take:
                    break

            if order.side_action == "buy" and cash_spent_now > ZERO:
                order.spent_cash_usd += cash_spent_now
            if order.side_action == "sell" and cash_received_now > ZERO:
                order.received_cash_usd += cash_received_now

            if filled_now == ZERO and order.time_in_force != "ioc" and order.is_active and not consumed_mutated:
                continue

            order.updated_at_utc = arrival_utc
            if order.remaining_qty <= ZERO:
                order.state = "filled"
                self._release_unused_reserve(order)
            elif order.time_in_force == "ioc":
                order.state = "filled_partial_ioc" if order.filled_qty > ZERO else "expired_unfilled"
                self._release_unused_reserve(order)
            elif filled_now > ZERO:
                order.state = "partially_filled"

            if not order.is_active:
                self._active_order_ids.discard(oid)

            ep_just_closed = False
            if order.side_action == "sell":
                exit_reason = self.episode_meta[order.episode_id].get("pending_exit_reason") or order.reason
                ep_just_closed = self._apply_episode_flat_close_check(order.episode_id, arrival_utc, exit_reason)
            elif order.state == "expired_unfilled":
                self._apply_episode_unfilled_check(order.episode_id, arrival_utc)

            self._commit_transition(
                orders=[order],
                episode_ids=[order.episode_id],
                fills_recorded_delta=fills_count_now,
                contracts_hundredths_delta=contracts_hundredths_now,
                completed_episodes_delta=1 if ep_just_closed else 0,
                assign_completion_ordinal=ep_just_closed,
            )

            if filled_now > ZERO or order.state.startswith(("expired", "filled_partial_ioc")):
                events.append(
                    {
                        "intent_id": order.intent_id,
                        "state": order.state,
                        "filled_now": format(filled_now, "f"),
                    }
                )
        return events

    def settle_market(self, ticker: str, *, outcome_yes: bool, settled_at_utc: str) -> list[str]:
        """Atomically cancel pending orders and settle any remaining open episode quantity at $1 / $0."""
        settled_ids: list[str] = []
        cancelled_orders: list[PaperOrderIntent] = []
        for oid in list(self._active_order_ids):
            order = self.orders.get(oid)
            if order is None or not order.is_active:
                self._active_order_ids.discard(oid)
                continue
            if order.ticker == ticker:
                order.state = "cancelled_at_settlement"
                order.updated_at_utc = settled_at_utc
                self._release_unused_reserve(order)
                self._active_order_ids.discard(oid)
                cancelled_orders.append(order)

        if cancelled_orders:
            self._commit_transition(orders=cancelled_orders)

        for ep_id, ledger in self.episodes.items():
            meta = self.episode_meta[ep_id]
            if ledger.ticker == ticker and meta["state"] == "open":
                if ledger.open_quantity > ZERO:
                    payout = ledger.record_settlement(outcome_yes)
                    self.cash_balance_usd += payout
                    ep_just_closed = self._apply_episode_flat_close_check(ep_id, settled_at_utc, "market_settlement")
                    self._commit_transition(
                        episode_ids=[ep_id],
                        completed_episodes_delta=1 if ep_just_closed else 0,
                        assign_completion_ordinal=ep_just_closed,
                    )
                    settled_ids.append(ep_id)
                elif ledger.total_bought_qty == ZERO:
                    meta["state"] = "cancelled_unfilled"
                    meta["closed_at_utc"] = settled_at_utc
                    meta["exit_reason"] = "unfilled_entry"
                    self._commit_transition(episode_ids=[ep_id])
        return settled_ids
