"""Offline, myopic cash-value comparisons for a $1 binary outcome position.

This module has no network, credentials, account access, or order submission.
Prices and probabilities in the examples are hypothetical, not live quotes.

Fee model: standard quadratic taker fee, multiplier 1 by default. Each helper
models exactly one fill with no prior rounding accumulator. Kalshi's documented
fee is rounded UP to $0.000001; signed balance change is rounded DOWN to the
member's precision grid ($0.0001 direct, $0.01 non-direct). Sells therefore use
floor(quantity * price - fee), not rounded purchase cost or gross proceeds.
Partial-fill accumulator rebates require a separate order-level simulator.

Source: https://docs.kalshi.com/getting_started/fee_rounding

Hold versus exit compares expected settlement cash with executable net sale
proceeds. Original entry cost cancels in that marginal comparison, while still
remaining in realized/expected trade P&L and bankroll accounting. A positive
hold value versus exit does not imply that buying more at the ASK is attractive.

These are immediate expected-cash comparisons, NOT an optimal dynamic policy:
they do not price the option to wait, future information, probability uncertainty,
portfolio correlation, risk preferences, bid/ask depth, latency, or future fills.
The assumed bid or ask must be executable for the ENTIRE requested quantity.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path

D = Decimal
TAKER_COEFFICIENT = D('0.07')
FEE_PRECISION = D('0.000001')
DIRECT_PRECISION = D('0.0001')
NON_DIRECT_PRECISION = D('0.01')


def decimal(value) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else D(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'Not a decimal number: {value!r}') from exc
    if not result.is_finite():
        raise ValueError('Values must be finite')
    return result


def probability(value) -> Decimal:
    result = decimal(value)
    if not D('0') <= result <= D('1'):
        raise ValueError('Price and probability must be between zero and one')
    return result


def quantity(value) -> Decimal:
    result = decimal(value)
    if result < 0:
        raise ValueError('Quantity cannot be negative')
    return result


def precision_grid(value) -> Decimal:
    result = decimal(value)
    if result not in (DIRECT_PRECISION, NON_DIRECT_PRECISION):
        raise ValueError('Supported balance precisions are 0.0001 and 0.01 dollars')
    return result


def single_fill_taker_fee(price, contracts, multiplier='1') -> Decimal:
    """Trade fee before balance-alignment fee or any accumulator rebate."""
    p, n, m = probability(price), quantity(contracts), quantity(multiplier)
    model_fee = m * TAKER_COEFFICIENT * n * p * (1-p)
    return model_fee.quantize(FEE_PRECISION, rounding=ROUND_CEILING)


def net_buy_cost(price, contracts, *, precision='0.0001', multiplier='1') -> Decimal:
    """Positive cash debit for one BUY fill, inclusive of taker/alignment fee."""
    p, n, grid = probability(price), quantity(contracts), precision_grid(precision)
    signed_revenue = -p*n
    change = (signed_revenue-single_fill_taker_fee(p,n,multiplier)).quantize(grid, rounding=ROUND_FLOOR)
    return -change


def net_sell_proceeds(price, contracts, *, precision='0.0001', multiplier='1') -> Decimal:
    """Positive cash credit for one SELL fill, after taker/alignment fee."""
    p, n, grid = probability(price), quantity(contracts), precision_grid(precision)
    signed_revenue = p*n
    return (signed_revenue-single_fill_taker_fee(p,n,multiplier)).quantize(grid, rounding=ROUND_FLOOR)


def compare_position_actions(*, probability_win, position_quantity, bid, ask,
                             additional_quantity='0', reduce_quantity='0',
                             original_total_cost=None, cash_available=None,
                             precision='0.0001', multiplier='1') -> dict:
    """Return action values, not orders or a recommended policy.

    All amounts refer to the purchased outcome (YES in the examples). For NO,
    supply that outcome's probability and executable bid/ask. Each separate
    action is hypothetical; a reduce action and a full exit are alternatives.
    Cash available, if supplied, checks the incremental purchase only. This
    simple affordability check is not an overall bankroll/exposure constraint.
    """
    p = probability(probability_win)
    held, add, reduce = quantity(position_quantity), quantity(additional_quantity), quantity(reduce_quantity)
    bid, ask = probability(bid), probability(ask)
    if reduce > held:
        raise ValueError('Cannot reduce more contracts than the position holds')
    if bid > ask:
        raise ValueError('This baseline expects an ordinary bid no greater than ask')
    options = dict(precision=precision, multiplier=multiplier)
    cost = quantity(original_total_cost) if original_total_cost is not None else None
    cash = quantity(cash_available) if cash_available is not None else None

    hold = p*held
    exit_proceeds = net_sell_proceeds(bid,held,**options)
    add_cost = net_buy_cost(ask,add,**options)
    reduction_cash = net_sell_proceeds(bid,reduce,**options)
    retained = held-reduce
    reduced_value = reduction_cash+p*retained

    result = {
        'probability_assumption':p,
        'position_quantity':held,
        'executable_bid_assumption':bid,
        'executable_ask_assumption':ask,
        'hold':{'expected_settlement_cash_usd':hold,
                'minimum_settlement_cash_usd':D('0'),
                'maximum_settlement_cash_usd':held},
        'exit':{'quantity_sold':held,'net_cash_received_usd':exit_proceeds},
        'hold_minus_exit_expected_cash_usd':hold-exit_proceeds,
        'incremental_purchase':{
            'interpretation':'enter' if held == 0 else 'add',
            'quantity':add,
            'all_in_cash_required_usd':add_cost,
            'expected_incremental_settlement_cash_usd':p*add,
            'expected_incremental_profit_usd':p*add-add_cost,
            'maximum_incremental_loss_usd':add_cost,
            'maximum_incremental_profit_usd':add-add_cost,
            'new_total_outcome_quantity':held+add,
            'affordable_with_supplied_cash':None if cash is None else add_cost <= cash,
        },
        'reduce':{
            'quantity_sold':reduce,
            'quantity_retained':retained,
            'net_cash_received_usd':reduction_cash,
            'expected_remaining_settlement_cash_usd':p*retained,
            'net_sale_plus_expected_remaining_settlement_usd':reduced_value,
            'expected_cash_change_vs_holding_all_usd':reduced_value-hold,
        },
        'wait_option_value':'Not estimated: future quotes, information, and execution opportunities are absent.',
    }
    if cost is not None:
        result['original_entry_accounting'] = {
            'original_total_cash_debit_including_entry_fee_usd':cost,
            'hold_expected_trade_profit_usd':hold-cost,
            'full_exit_realized_round_trip_profit_usd':exit_proceeds-cost,
            'original_cash_lost_if_held_to_zero_settlement_usd':cost,
            'hold_plus_incremental_purchase_total_cash_debit_usd':cost+add_cost,
            'note':'Original entry cost is included in full-trade P&L; it cancels when comparing hold and exit from the current state.',
        }
    if cash is not None:
        result['cash_accounting'] = {
            'cash_available_before_action_usd':cash,
            'cash_after_incremental_purchase_usd':cash-add_cost,
            'cash_after_exit_usd':cash+exit_proceeds,
            'cash_after_reduction_usd':cash+reduction_cash,
            'note':'Inventory, outstanding orders, and other positions require additional aggregate exposure controls.',
        }
    return result


def examples() -> dict:
    entry_cost = net_buy_cost('0.55','100')
    return {
        'assumptions':{
            'hypothetical_only':True,
            'payout_per_winning_contract_usd':'1',
            'side':'YES',
            'original_entry_price':'0.55',
            'original_position_quantity':'100',
            'original_all_in_entry_cost_usd':entry_cost,
            'fees':'Current standard quadratic taker coefficient 0.07, multiplier 1, direct-member balance precision 0.0001; one fill per action.',
            'liquidity':'Assumes the entire requested quantity fills at each stated bid or ask.',
            'interpretation':'Myopic expected cash only; not an optimal policy or a live instruction.',
        },
        'exit_at_loss_example':compare_position_actions(
            probability_win='0.33',position_quantity='100',bid='0.40',ask='0.42',
            additional_quantity='0',reduce_quantity='50',original_total_cost=entry_cost),
        'hold_but_do_not_add_example':compare_position_actions(
            probability_win='0.58',position_quantity='100',bid='0.45',ask='0.57',
            additional_quantity='100',reduce_quantity='50',original_total_cost=entry_cost),
    }


def arithmetic_checks():
    # This boundary catches the important BUY ceiling versus SELL floor distinction.
    assert net_buy_cost('0.55',1) == D('0.5674')
    assert net_sell_proceeds('0.55',1) == D('0.5326')
    assert net_buy_cost('0.55',1,precision='0.01') == D('0.57')
    assert net_sell_proceeds('0.55',1,precision='0.01') == D('0.53')
    assert net_buy_cost('0.55',0) == net_sell_proceeds('0.55',0) == 0
    assert net_buy_cost('0.55',100) == D('56.7325')
    assert net_sell_proceeds('0.40',100) == D('38.3200')
    assert net_sell_proceeds('0.45',100) == D('43.2675')
    assert net_buy_cost('0.57',100) == D('58.7157')
    result = examples()
    first = result['exit_at_loss_example']
    second = result['hold_but_do_not_add_example']
    assert first['hold']['expected_settlement_cash_usd'] == D('33')
    assert first['hold_minus_exit_expected_cash_usd'] == D('-5.32')
    assert first['original_entry_accounting']['full_exit_realized_round_trip_profit_usd'] == D('-18.4125')
    assert first['original_entry_accounting']['hold_expected_trade_profit_usd'] == D('-23.7325')
    # Entry cost cancels from the marginal comparison without disappearing from P&L.
    assert (first['original_entry_accounting']['hold_expected_trade_profit_usd']
            -first['original_entry_accounting']['full_exit_realized_round_trip_profit_usd']
            ==first['hold_minus_exit_expected_cash_usd'])
    assert second['hold']['expected_settlement_cash_usd'] == D('58')
    assert second['hold_minus_exit_expected_cash_usd'] == D('14.7325')
    assert second['incremental_purchase']['expected_incremental_profit_usd'] == D('-0.7157')
    # A lower bid must not increase sale proceeds; larger size needs more cash.
    assert net_sell_proceeds('0.40',100) < net_sell_proceeds('0.45',100)
    assert net_buy_cost('0.57',101) > net_buy_cost('0.57',100)
    return result


if __name__ == '__main__':
    payload = arithmetic_checks()
    output = Path(__file__).resolve().parent/'results'
    output.mkdir(exist_ok=True)
    serialized = json.dumps(payload,indent=2,default=lambda x:format(x,'f') if isinstance(x,Decimal) else str(x))+'\n'
    (output/'action_examples.json').write_text(serialized)
    print(serialized,end='')
