"""Exact Decimal fee, price-grid, depth-walking, and 3%-net target accounting for KXBTC15M.

References:
- Kalshi fee rounding: https://docs.kalshi.com/getting_started/fee_rounding
- Kalshi fixed-point & price_ranges: https://docs.kalshi.com/getting_started/fixed_point_migration
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from functools import lru_cache
from typing import Iterable, Sequence

D = Decimal
ZERO = D("0")
ONE = D("1")
DEFAULT_TARGET_ROI = D("0.03")

TARGET_ELIGIBLE_EXIT_REASONS = (
    "target_3pct",
    "mechanical_3pct_net_target",
    "market_settlement",
    "fair_value_overpriced_bid_exit",
)


def is_realized_target_hit(
    exit_reason: str | None,
    net_return: object,
    target_roi: object | None,
) -> bool:
    """Exact realized-return target check (zero tolerance slack) shared across replay, walk-forward, and analogue model."""
    if str(exit_reason or "") not in TARGET_ELIGIBLE_EXIT_REASONS:
        return False
    ret_dec = to_decimal(net_return)
    if target_roi is None:
        return ret_dec > ZERO
    return ret_dec >= to_decimal(target_roi)

TAKER_COEFFICIENT = D("0.07")
FEE_PRECISION = D("0.000001")
DIRECT_PRECISION = D("0.0001")
NON_DIRECT_PRECISION = D("0.01")

DEFAULT_TAPERED_PRICE_RANGES: tuple[dict[str, str], ...] = (
    {"start": "0.0000", "end": "0.1000", "step": "0.0010"},
    {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
    {"start": "0.9000", "end": "1.0000", "step": "0.0010"},
)


def to_decimal(value: object) -> Decimal:
    """Convert numeric input to a finite Decimal."""
    try:
        result = value if isinstance(value, Decimal) else D(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Not a valid decimal value: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"Decimal value must be finite: {value!r}")
    return result


def validate_price(value: object) -> Decimal:
    """Validate a binary contract price in [0, 1]."""
    price = to_decimal(value)
    if not ZERO <= price <= ONE:
        raise ValueError(f"Price must be in [0, 1], got {price}")
    return price


def validate_quantity(value: object) -> Decimal:
    """Validate a nonnegative contract or cash quantity."""
    qty = to_decimal(value)
    if qty < ZERO:
        raise ValueError(f"Quantity must be nonnegative, got {qty}")
    return qty


def validate_precision(value: object) -> Decimal:
    """Validate Kalshi balance alignment precision ($0.0001 direct or $0.01 non-direct)."""
    grid = to_decimal(value)
    if grid not in (DIRECT_PRECISION, NON_DIRECT_PRECISION):
        raise ValueError(f"Supported balance precisions are 0.0001 and 0.01, got {grid}")
    return grid


def _ranges_cache_key(
    price_ranges: Sequence[dict[str, str]] | None = None,
) -> tuple[tuple[str, str, str], ...]:
    ranges = price_ranges if price_ranges else DEFAULT_TAPERED_PRICE_RANGES
    return tuple((str(band["start"]), str(band["end"]), str(band["step"])) for band in ranges)


@lru_cache(maxsize=32)
def _cached_expand_price_grid(
    ranges_key: tuple[tuple[str, str, str], ...],
    include_endpoints: bool,
) -> tuple[Decimal, ...]:
    levels: set[Decimal] = set()
    for start_s, end_s, step_s in ranges_key:
        start = validate_price(start_s)
        end = validate_price(end_s)
        step = to_decimal(step_s)
        if step <= ZERO or start > end:
            raise ValueError(f"Invalid price_ranges band: {(start_s, end_s, step_s)!r}")
        level = start
        while level <= end:
            if include_endpoints or (ZERO < level < ONE):
                levels.add(level)
            level += step
    return tuple(sorted(levels))


@lru_cache(maxsize=32)
def _cached_grid_index_map(
    ranges_key: tuple[tuple[str, str, str], ...],
) -> dict[Decimal, int]:
    grid = _cached_expand_price_grid(ranges_key, False)
    return {lvl: idx for idx, lvl in enumerate(grid)}


def expand_price_grid(
    price_ranges: Sequence[dict[str, str]] | None = None,
    *,
    include_endpoints: bool = False,
) -> list[Decimal]:
    """Expand a market's dynamic price_ranges array into sorted valid Decimal grid levels."""
    return list(_cached_expand_price_grid(_ranges_cache_key(price_ranges), include_endpoints))


def snap_price_to_grid(
    price: object,
    price_ranges: Sequence[dict[str, str]] | None = None,
) -> bool:
    """Return True if price lies exactly on the supplied market price_ranges grid."""
    target = validate_price(price)
    ranges = price_ranges if price_ranges else DEFAULT_TAPERED_PRICE_RANGES
    for band in ranges:
        start = validate_price(band["start"])
        end = validate_price(band["end"])
        step = to_decimal(band["step"])
        if start <= target <= end:
            remainder = (target - start) % step
            if remainder == ZERO:
                return True
    return False


def single_fill_taker_fee(
    price: object,
    contracts: object,
    *,
    multiplier: object = ONE,
    taker_coeff: object = TAKER_COEFFICIENT,
) -> Decimal:
    """Compute Kalshi's quadratic taker model fee rounded UP to $0.000001."""
    p = validate_price(price)
    n = validate_quantity(contracts)
    m = validate_quantity(multiplier)
    a = validate_quantity(taker_coeff)
    if n == ZERO:
        return D("0.000000")
    model_fee = m * a * n * p * (ONE - p)
    return model_fee.quantize(FEE_PRECISION, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class FillFeeBreakdown:
    """Per-fill Kalshi fee rounding and accumulator output."""

    price: Decimal
    contracts: Decimal
    signed_revenue: Decimal
    trade_fee: Decimal
    aligned_change: Decimal
    rounding_fee: Decimal
    rebate: Decimal
    net_fee: Decimal
    cash_delta: Decimal
    carried_accumulator: Decimal


class OrderFeeAccumulator:
    """Maintains Kalshi's per-order rounding overpayment accumulator across partial fills."""

    def __init__(
        self,
        *,
        balance_precision: object = DIRECT_PRECISION,
        multiplier: object = ONE,
        taker_coeff: object = TAKER_COEFFICIENT,
    ) -> None:
        self.balance_precision = validate_precision(balance_precision)
        self.multiplier = validate_quantity(multiplier)
        self.taker_coeff = validate_quantity(taker_coeff)
        self.accumulator = D("0.000000")

    def apply_fill(
        self,
        *,
        side_action: str,
        price: object,
        contracts: object,
        is_taker: bool = True,
    ) -> FillFeeBreakdown:
        """Apply Kalshi's 5-step fee rounding & rebate mechanics to one fill."""
        p = validate_price(price)
        n = validate_quantity(contracts)
        if side_action not in ("buy", "sell"):
            raise ValueError(f"side_action must be 'buy' or 'sell', got {side_action!r}")
        if n == ZERO:
            return FillFeeBreakdown(
                price=p,
                contracts=ZERO,
                signed_revenue=ZERO,
                trade_fee=D("0.000000"),
                aligned_change=ZERO,
                rounding_fee=D("0.000000"),
                rebate=ZERO,
                net_fee=D("0.000000"),
                cash_delta=ZERO,
                carried_accumulator=self.accumulator,
            )

        signed_revenue = -(p * n) if side_action == "buy" else (p * n)
        trade_fee = (
            single_fill_taker_fee(p, n, multiplier=self.multiplier, taker_coeff=self.taker_coeff)
            if is_taker
            else D("0.000000")
        )
        aligned_change = (signed_revenue - trade_fee).quantize(self.balance_precision, rounding=ROUND_FLOOR)
        rounding_fee = (signed_revenue - trade_fee) - aligned_change

        acc_before_rebate = self.accumulator + rounding_fee
        gross_fee = trade_fee + rounding_fee
        acc_increments = (
            (acc_before_rebate / self.balance_precision).to_integral_value(rounding=ROUND_FLOOR)
            * self.balance_precision
        )
        max_rebate_increments = (
            (gross_fee / self.balance_precision).to_integral_value(rounding=ROUND_FLOOR)
            * self.balance_precision
        )
        rebate = max(ZERO, min(acc_increments, max_rebate_increments))
        self.accumulator = acc_before_rebate - rebate
        cash_delta = aligned_change + rebate
        net_fee = gross_fee - rebate

        return FillFeeBreakdown(
            price=p,
            contracts=n,
            signed_revenue=signed_revenue,
            trade_fee=trade_fee,
            aligned_change=aligned_change,
            rounding_fee=rounding_fee,
            rebate=rebate,
            net_fee=net_fee,
            cash_delta=cash_delta,
            carried_accumulator=self.accumulator,
        )


def net_buy_cost(
    price: object,
    contracts: object,
    *,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
) -> Decimal:
    """Positive cash debit for a single BUY fill inclusive of taker/rounding fees."""
    acc = OrderFeeAccumulator(balance_precision=precision, multiplier=multiplier)
    fill = acc.apply_fill(side_action="buy", price=price, contracts=contracts, is_taker=True)
    return -fill.cash_delta


def net_sell_proceeds(
    price: object,
    contracts: object,
    *,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
) -> Decimal:
    """Positive cash credit for a single SELL fill after taker/rounding fees."""
    acc = OrderFeeAccumulator(balance_precision=precision, multiplier=multiplier)
    fill = acc.apply_fill(side_action="sell", price=price, contracts=contracts, is_taker=True)
    return fill.cash_delta


@dataclass(frozen=True)
class DepthExecutionQuote:
    """Result of walking resting book depth for a buy or sell quantity."""

    side_action: str
    requested_qty: Decimal
    fillable_qty: Decimal
    fully_fillable: bool
    gross_usd: Decimal
    total_fee_usd: Decimal
    net_cash_usd: Decimal
    worst_fill_price: Decimal | None
    vwap_price: Decimal | None
    levels_consumed: int
    fills: tuple[FillFeeBreakdown, ...] = ()

    def to_dict(self) -> dict:
        return {
            "side_action": self.side_action,
            "requested_qty": format(self.requested_qty, "f"),
            "fillable_qty": format(self.fillable_qty, "f"),
            "fully_fillable": self.fully_fillable,
            "gross_usd": format(self.gross_usd, "f"),
            "total_fee_usd": format(self.total_fee_usd, "f"),
            "net_cash_usd": format(self.net_cash_usd, "f"),
            "worst_fill_price": format(self.worst_fill_price, "f") if self.worst_fill_price is not None else None,
            "vwap_price": format(self.vwap_price, "f") if self.vwap_price is not None else None,
            "levels_consumed": self.levels_consumed,
        }


def _walk_book(
    *,
    side_action: str,
    levels: Iterable[tuple[Decimal, Decimal]],
    target_contracts: object,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
) -> DepthExecutionQuote:
    requested = validate_quantity(target_contracts)
    acc = OrderFeeAccumulator(balance_precision=precision, multiplier=multiplier)
    remaining = requested
    filled = ZERO
    gross_usd = ZERO
    total_fee_usd = ZERO
    net_cash_delta = ZERO
    worst_price: Decimal | None = None
    fills: list[FillFeeBreakdown] = []

    for raw_price, raw_size in levels:
        if remaining <= ZERO:
            break
        price = validate_price(raw_price)
        avail = validate_quantity(raw_size)
        if avail <= ZERO:
            continue
        take = min(remaining, avail)
        fill = acc.apply_fill(side_action=side_action, price=price, contracts=take, is_taker=True)
        fills.append(fill)
        filled += take
        remaining -= take
        gross_usd += price * take
        total_fee_usd += fill.net_fee
        net_cash_delta += fill.cash_delta
        worst_price = price

    net_cash_usd = (-net_cash_delta) if side_action == "buy" else net_cash_delta
    vwap = (gross_usd / filled) if filled > ZERO else None
    return DepthExecutionQuote(
        side_action=side_action,
        requested_qty=requested,
        fillable_qty=filled,
        fully_fillable=(requested > ZERO and filled >= requested),
        gross_usd=gross_usd,
        total_fee_usd=total_fee_usd,
        net_cash_usd=net_cash_usd,
        worst_fill_price=worst_price,
        vwap_price=vwap,
        levels_consumed=len(fills),
        fills=tuple(fills),
    )


def walk_book_to_buy(
    asks_ascending: Sequence[tuple[Decimal, Decimal]],
    target_contracts: object,
    *,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
) -> DepthExecutionQuote:
    """Compute exact buy debit across ascending ask levels."""
    return _walk_book(
        side_action="buy",
        levels=asks_ascending,
        target_contracts=target_contracts,
        precision=precision,
        multiplier=multiplier,
    )


def walk_book_to_sell(
    bids_descending: Sequence[tuple[Decimal, Decimal]],
    target_contracts: object,
    *,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
) -> DepthExecutionQuote:
    """Compute exact net liquidation proceeds across descending bid levels."""
    return _walk_book(
        side_action="sell",
        levels=bids_descending,
        target_contracts=target_contracts,
        precision=precision,
        multiplier=multiplier,
    )


def continuous_exit_threshold(
    entry_total_cost: object,
    contracts: object,
    *,
    target_roi: object = DEFAULT_TARGET_ROI,
    multiplier: object = ONE,
) -> Decimal | None:
    """Analytical bid price before grid snapping / exit fee alignment; None if unreachable at $1."""
    cost = validate_quantity(entry_total_cost)
    n = validate_quantity(contracts)
    target = validate_quantity(target_roi)
    m = validate_quantity(multiplier)
    if cost <= ZERO or n <= ZERO:
        raise ValueError("Positive entry_total_cost and contracts required")
    required_per_contract = cost * (ONE + target) / n
    if required_per_contract > ONE:
        return None
    a = TAKER_COEFFICIENT * m
    with localcontext() as ctx:
        ctx.prec = 40
        if a == ZERO:
            return +required_per_contract
        root = (ONE - a) * (ONE - a) + D("4") * a * required_per_contract
        return +(D("2") * required_per_contract / ((ONE - a) + root.sqrt()))


@lru_cache(maxsize=256)
def _cached_grid_sell_proceeds(
    ranges_key: tuple[tuple[str, str, str], ...],
    contracts: Decimal,
    precision: Decimal,
    multiplier: Decimal,
    include_payout_endpoints: bool,
) -> tuple[tuple[Decimal, Decimal], ...]:
    grid = _cached_expand_price_grid(ranges_key, include_payout_endpoints)
    return tuple(
        (bid, net_sell_proceeds(bid, contracts, precision=precision, multiplier=multiplier))
        for bid in grid
    )


def minimum_exit_grid_bid(
    entry_total_cost: object,
    contracts: object,
    *,
    target_roi: object = DEFAULT_TARGET_ROI,
    price_ranges: Sequence[dict[str, str]] | None = None,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
    include_payout_endpoints: bool = False,
) -> Decimal | None:
    """First grid bid whose exact net sale cash meets or exceeds (1 + target_roi) * C."""
    cost = validate_quantity(entry_total_cost)
    qty = validate_quantity(contracts)
    prec = validate_precision(precision)
    mult = validate_quantity(multiplier)
    target = validate_quantity(target_roi)
    required_proceeds = cost * (ONE + target)
    for bid, proceeds in _cached_grid_sell_proceeds(
        _ranges_cache_key(price_ranges), qty, prec, mult, include_payout_endpoints
    ):
        if proceeds >= required_proceeds:
            return bid
    return None


@dataclass
class PositionEpisodeLedger:
    """Exact episode cash-flow ledger preserving original committed cash across partial exits/adds."""

    episode_id: str
    ticker: str
    side: str
    target_roi: Decimal | None = DEFAULT_TARGET_ROI
    balance_precision: Decimal = DIRECT_PRECISION
    fee_multiplier: Decimal = ONE
    committed_cash_usd: Decimal = ZERO
    realized_net_proceeds_usd: Decimal = ZERO
    open_quantity: Decimal = ZERO
    total_bought_qty: Decimal = ZERO
    total_sold_qty: Decimal = ZERO
    total_fees_usd: Decimal = ZERO
    buy_fill_count: int = 0
    sell_fill_count: int = 0
    history: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {self.side!r}")
        self.target_roi = validate_quantity(self.target_roi) if self.target_roi is not None else None
        self.balance_precision = validate_precision(self.balance_precision)
        self.fee_multiplier = validate_quantity(self.fee_multiplier)

    @property
    def required_total_proceeds_usd(self) -> Decimal | None:
        if self.target_roi is None:
            return None
        return self.committed_cash_usd * (ONE + self.target_roi)

    @property
    def required_remaining_net_proceeds_usd(self) -> Decimal | None:
        req = self.required_total_proceeds_usd
        if req is None:
            return None
        return req - self.realized_net_proceeds_usd

    def record_buy_fill(
        self,
        *,
        price: object,
        contracts: object,
        is_taker: bool = True,
        accumulator: OrderFeeAccumulator | None = None,
    ) -> FillFeeBreakdown:
        acc = accumulator or OrderFeeAccumulator(
            balance_precision=self.balance_precision,
            multiplier=self.fee_multiplier,
        )
        fill = acc.apply_fill(side_action="buy", price=price, contracts=contracts, is_taker=is_taker)
        if fill.contracts > ZERO:
            self.committed_cash_usd += -fill.cash_delta
            self.open_quantity += fill.contracts
            self.total_bought_qty += fill.contracts
            self.total_fees_usd += fill.net_fee
            self.buy_fill_count += 1
            self.history.append(
                {
                    "action": "buy",
                    "price": format(fill.price, "f"),
                    "contracts": format(fill.contracts, "f"),
                    "cash_delta": format(fill.cash_delta, "f"),
                    "net_fee": format(fill.net_fee, "f"),
                }
            )
        return fill

    def record_sell_fill(
        self,
        *,
        price: object,
        contracts: object,
        is_taker: bool = True,
        accumulator: OrderFeeAccumulator | None = None,
    ) -> FillFeeBreakdown:
        qty = validate_quantity(contracts)
        if qty > self.open_quantity:
            raise ValueError(
                f"Cannot sell {qty} contracts when only {self.open_quantity} open"
            )
        acc = accumulator or OrderFeeAccumulator(
            balance_precision=self.balance_precision,
            multiplier=self.fee_multiplier,
        )
        fill = acc.apply_fill(side_action="sell", price=price, contracts=qty, is_taker=is_taker)
        if fill.contracts > ZERO:
            self.realized_net_proceeds_usd += fill.cash_delta
            self.open_quantity -= fill.contracts
            self.total_sold_qty += fill.contracts
            self.total_fees_usd += fill.net_fee
            self.sell_fill_count += 1
            self.history.append(
                {
                    "action": "sell",
                    "price": format(fill.price, "f"),
                    "contracts": format(fill.contracts, "f"),
                    "cash_delta": format(fill.cash_delta, "f"),
                    "net_fee": format(fill.net_fee, "f"),
                }
            )
        return fill

    def record_settlement(self, outcome_yes: bool) -> Decimal:
        """Settle remaining open quantity at $1.00 if won else $0.00 (no exit fee assumed)."""
        if self.open_quantity <= ZERO:
            return ZERO
        won = (self.side == "yes" and outcome_yes) or (self.side == "no" and not outcome_yes)
        payout = self.open_quantity if won else ZERO
        self.realized_net_proceeds_usd += payout
        settled_qty = self.open_quantity
        self.open_quantity = ZERO
        self.history.append(
            {
                "action": "settlement",
                "contracts": format(settled_qty, "f"),
                "won": won,
                "cash_delta": format(payout, "f"),
            }
        )
        return payout

    def evaluate_liquidation(
        self,
        bids_descending: Sequence[tuple[Decimal, Decimal]],
    ) -> dict:
        """Evaluate current R = R_realized + exec_net_liquidation(open_qty) vs 1.03 * C."""
        if self.committed_cash_usd <= ZERO:
            raise ValueError("Cannot evaluate episode with zero committed cash")
        if self.open_quantity == ZERO:
            total_r = self.realized_net_proceeds_usd
            net_ret = (total_r - self.committed_cash_usd) / self.committed_cash_usd
            req_tot = self.required_total_proceeds_usd
            req_rem = self.required_remaining_net_proceeds_usd
            return {
                "episode_id": self.episode_id,
                "open_quantity": "0",
                "committed_cash_usd": format(self.committed_cash_usd, "f"),
                "realized_net_proceeds_usd": format(self.realized_net_proceeds_usd, "f"),
                "remaining_liquidation_net_usd": "0",
                "total_value_R_usd": format(total_r, "f"),
                "required_total_R_usd": format(req_tot, "f") if req_tot is not None else None,
                "required_remaining_net_usd": format(req_rem, "f") if req_rem is not None else None,
                "net_return": format(net_ret, "f"),
                "fully_fillable": True,
                "target_met": (req_tot is not None) and (total_r >= req_tot),
            }

        liq = walk_book_to_sell(
            bids_descending,
            self.open_quantity,
            precision=self.balance_precision,
            multiplier=self.fee_multiplier,
        )
        total_r = self.realized_net_proceeds_usd + liq.net_cash_usd
        net_ret = (total_r - self.committed_cash_usd) / self.committed_cash_usd
        req_tot = self.required_total_proceeds_usd
        req_rem = self.required_remaining_net_proceeds_usd
        return {
            "episode_id": self.episode_id,
            "open_quantity": format(self.open_quantity, "f"),
            "committed_cash_usd": format(self.committed_cash_usd, "f"),
            "realized_net_proceeds_usd": format(self.realized_net_proceeds_usd, "f"),
            "remaining_liquidation_net_usd": format(liq.net_cash_usd, "f"),
            "total_value_R_usd": format(total_r, "f"),
            "required_total_R_usd": format(req_tot, "f") if req_tot is not None else None,
            "required_remaining_net_usd": format(req_rem, "f") if req_rem is not None else None,
            "net_return": format(net_ret, "f"),
            "fully_fillable": liq.fully_fillable,
            "fillable_qty": format(liq.fillable_qty, "f"),
            "target_met": (req_tot is not None) and liq.fully_fillable and (total_r >= req_tot),
        }


def audit_entry_friction(
    *,
    side: str,
    asks_ascending: Sequence[tuple[Decimal, Decimal]],
    bids_descending: Sequence[tuple[Decimal, Decimal]],
    contracts: object = D("100"),
    price_ranges: Sequence[dict[str, str]] | None = None,
    precision: object = DIRECT_PRECISION,
    multiplier: object = ONE,
    target_roi: object | None = DEFAULT_TARGET_ROI,
) -> dict:
    """Compute exact entry friction, immediate liquidation drag, and target/settlement reachability."""
    if side not in ("yes", "no"):
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    qty = validate_quantity(contracts)
    if qty <= ZERO:
        raise ValueError("contracts must be positive")
    target = validate_quantity(target_roi) if target_roi is not None else None
    grid_idx_map = _cached_grid_index_map(_ranges_cache_key(price_ranges))

    best_ask = asks_ascending[0][0] if asks_ascending else None
    best_bid = bids_descending[0][0] if bids_descending else None
    entry_quote = walk_book_to_buy(asks_ascending, qty, precision=precision, multiplier=multiplier)
    exit_quote = walk_book_to_sell(bids_descending, qty, precision=precision, multiplier=multiplier)

    reasons: list[str] = []
    if not asks_ascending:
        reasons.append("no_ask_liquidity")
    elif not entry_quote.fully_fillable:
        reasons.append("insufficient_ask_depth")
    elif entry_quote.net_cash_usd <= ZERO:
        reasons.append("non_positive_entry_cost")

    if not bids_descending:
        reasons.append("no_bid_liquidity")
    elif target is not None and not exit_quote.fully_fillable:
        reasons.append("insufficient_bid_depth_for_immediate_exit")

    if best_bid is not None and best_ask is not None and best_bid > best_ask:
        reasons.append("crossed_book_observed")

    committed_c: Decimal | None = None
    required_proceeds: Decimal | None = None
    first_target_bid: Decimal | None = None
    target_bid_net_proceeds: Decimal | None = None
    target_bid_actual_roi: Decimal | None = None
    immediate_net_roi: Decimal | None = None
    immediate_liquidation_drag: Decimal | None = None
    max_settlement_roi: Decimal | None = None
    required_bid_move: Decimal | None = None
    ticks_above_best_bid: int | None = None
    target_reachable_at_one_dollar: bool | None = None

    if entry_quote.fully_fillable and entry_quote.net_cash_usd > ZERO:
        committed_c = entry_quote.net_cash_usd
        max_settlement_roi = (qty - committed_c) / committed_c
        if target is None:
            target_reachable_at_one_dollar = qty > committed_c
            if not target_reachable_at_one_dollar:
                reasons.append("non_positive_settlement_upside")
        else:
            required_proceeds = committed_c * (ONE + target)
            target_reachable_at_one_dollar = qty >= required_proceeds
            if not target_reachable_at_one_dollar:
                reasons.append("target_mathematically_unreachable_even_at_settlement")

            first_target_bid = minimum_exit_grid_bid(
                committed_c,
                qty,
                target_roi=target,
                price_ranges=price_ranges,
                precision=precision,
                multiplier=multiplier,
                include_payout_endpoints=False,
            )
            if first_target_bid is None and target_reachable_at_one_dollar:
                reasons.append("no_interior_grid_bid_reaches_target")
            elif first_target_bid is not None:
                target_bid_net_proceeds = net_sell_proceeds(
                    first_target_bid, qty, precision=precision, multiplier=multiplier
                )
                target_bid_actual_roi = (target_bid_net_proceeds - committed_c) / committed_c
                if best_bid is not None:
                    required_bid_move = first_target_bid - best_bid
                    b_idx = grid_idx_map.get(best_bid)
                    t_idx = grid_idx_map.get(first_target_bid)
                    if b_idx is not None and t_idx is not None:
                        ticks_above_best_bid = t_idx - b_idx

        if exit_quote.fully_fillable:
            immediate_net_roi = (exit_quote.net_cash_usd - committed_c) / committed_c
            immediate_liquidation_drag = (committed_c - exit_quote.net_cash_usd) / committed_c

    return {
        "side": side,
        "requested_contracts": format(qty, "f"),
        "best_ask_dollars": format(best_ask, "f") if best_ask is not None else None,
        "best_bid_dollars": format(best_bid, "f") if best_bid is not None else None,
        "spread_dollars": format(best_ask - best_bid, "f") if (best_ask is not None and best_bid is not None) else None,
        "entry_quote": entry_quote.to_dict(),
        "immediate_exit_quote": exit_quote.to_dict(),
        "committed_cash_C_usd": format(committed_c, "f") if committed_c is not None else None,
        "required_net_proceeds_usd": format(required_proceeds, "f") if required_proceeds is not None else None,
        "immediate_net_roi": format(immediate_net_roi, "f") if immediate_net_roi is not None else None,
        "immediate_liquidation_drag": format(immediate_liquidation_drag, "f") if immediate_liquidation_drag is not None else None,
        "max_settlement_roi": format(max_settlement_roi, "f") if max_settlement_roi is not None else None,
        "target_reachable_at_one_dollar": target_reachable_at_one_dollar,
        "first_qualifying_grid_bid": format(first_target_bid, "f") if first_target_bid is not None else None,
        "net_proceeds_at_target_bid_usd": format(target_bid_net_proceeds, "f") if target_bid_net_proceeds is not None else None,
        "actual_roi_at_target_bid": format(target_bid_actual_roi, "f") if target_bid_actual_roi is not None else None,
        "required_bid_move_dollars": format(required_bid_move, "f") if required_bid_move is not None else None,
        "ticks_above_best_bid": ticks_above_best_bid,
        "eligible_for_study_entry": len(reasons) == 0,
        "ineligible_reasons": reasons,
    }
