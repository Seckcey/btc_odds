"""Offline, exact-fee +3% net take-profit arithmetic for KXBTC15M.

No network, account access, orders, or cross-exchange inputs. A fixed net target
does not depend on a model's expected future upside: target_met checks only the
current hypothetical liquidation cash against entry cash inclusive of fees.

All fees here are standard taker fees with multiplier 1 unless supplied otherwise.
The imported local action_values helpers model ONE fill per action, with current
direct-member $0.0001 balance precision and fee-model precision $0.000001.
Actual partial fills/rounding accumulators and ledger costs must be reconciled
separately. Use actual all-in entry cost when it is known.

Source snapshots, not promises about future market settings:
  https://docs.kalshi.com/getting_started/fee_rounding
  https://docs.kalshi.com/getting_started/fixed_point_migration
  Official market metadata: KXBTC15M-26DEC010030-30
  Official series metadata: KXBTC15M, fee_type quadratic, fee_multiplier 1

Read each market's actual price_ranges dynamically. The example grid has 0.001
steps at the edges and 0.01 in the center. A computed grid price is not evidence
that an executable bid, sufficient depth, or a fill exists at that price.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
import json
from pathlib import Path

from action_values import decimal, quantity, net_buy_cost, net_sell_proceeds

D = Decimal
TARGET = D('0.03')
CURRENT_PRICE_RANGES = (
    {'start':'0.0000','end':'0.1000','step':'0.0010'},
    {'start':'0.1000','end':'0.9000','step':'0.0100'},
    {'start':'0.9000','end':'1.0000','step':'0.0010'},
)


def grid_prices(price_ranges=CURRENT_PRICE_RANGES, *, include_payout_endpoints=False):
    """Return the Decimal grid; ordinary quote study excludes zero/one endpoints.

    Endpoint exclusion is a conservative study choice, not a claim that exchange
    schemas prohibit them. A $1 theoretical payout is considered separately and
    is never assumed to be an available liquidation bid.
    """
    levels = set()
    for band in price_ranges:
        start,end,step = (decimal(band[k]) for k in ('start','end','step'))
        if step <= 0 or not D('0') <= start <= end <= D('1'):
            raise ValueError('Invalid price range')
        level = start
        while level <= end:
            if include_payout_endpoints or D('0') < level < D('1'):
                levels.add(level)
            level += step
    return sorted(levels)


def net_roi(entry_total_cost, exit_bid, contracts, *, precision='0.0001', multiplier='1'):
    """Net return on original cash debit, including entry and exit fees."""
    cost = quantity(entry_total_cost)
    if cost == 0:
        raise ValueError('Entry cost must be positive for ROI')
    cash = net_sell_proceeds(exit_bid,contracts,precision=precision,multiplier=multiplier)
    return cash/cost-1


def target_met(entry_total_cost, exit_bid, contracts, *, target_roi=TARGET,
               precision='0.0001', multiplier='1'):
    """Exact cash comparison avoids rounded displayed-ROI trigger mistakes."""
    cost = quantity(entry_total_cost)
    target = quantity(target_roi)
    if cost <= 0:
        raise ValueError('Entry cost must be positive')
    required = cost*(1+target)
    proceeds = net_sell_proceeds(exit_bid,contracts,precision=precision,multiplier=multiplier)
    return proceeds >= required


def continuous_exit_threshold(entry_total_cost, contracts, *, target_roi=TARGET,
                              multiplier='1'):
    """Analytical bid threshold BEFORE exit fee/balance rounding or grid snapping.

    Net proceeds per contract at bid b are (1-a)b+a*b^2, a=.07*multiplier.
    Entry cost is already the supplied actual/rounded cash debit.
    Returns None if even a $1 payout cannot meet the target.
    """
    cost, n, target = quantity(entry_total_cost), quantity(contracts), quantity(target_roi)
    if n == 0 or cost == 0:
        raise ValueError('Positive quantity and entry cost required')
    a = D('0.07')*quantity(multiplier)
    required = cost*(1+target)/n
    if required > 1:
        return None
    with localcontext() as context:
        context.prec = 40
        if a == 0:
            return +required
        # Rationalized positive root is numerically stable near zero.
        root = (1-a)*(1-a)+4*a*required
        return +(2*required/((1-a)+root.sqrt()))


def minimum_exit_bid(entry_total_cost, contracts, *, target_roi=TARGET,
                     price_ranges=CURRENT_PRICE_RANGES, precision='0.0001',
                     multiplier='1', include_payout_endpoints=False):
    """First price on the supplied grid whose exact sale cash meets the target."""
    for bid in grid_prices(price_ranges,include_payout_endpoints=include_payout_endpoints):
        if target_met(entry_total_cost,bid,contracts,target_roi=target_roi,
                      precision=precision,multiplier=multiplier):
            return bid
    return None


def quote_target_summary(entry_price, contracts='100', *, target_roi=TARGET,
                         precision='0.0001', multiplier='1'):
    price, n, target = decimal(entry_price), quantity(contracts), quantity(target_roi)
    cost = net_buy_cost(price,n,precision=precision,multiplier=multiplier)
    bid = minimum_exit_bid(cost,n,target_roi=target,precision=precision,multiplier=multiplier)
    proceeds = None if bid is None else net_sell_proceeds(bid,n,precision=precision,multiplier=multiplier)
    required = cost*(1+target)
    grid = grid_prices()
    previous = None if bid is None or grid.index(bid)==0 else grid[grid.index(bid)-1]
    previous_cash = None if previous is None else net_sell_proceeds(previous,n,precision=precision,multiplier=multiplier)
    return {
        'entry_price':price,
        'contracts':n,
        'all_in_entry_cost_usd':cost,
        'target_net_roi':target,
        'required_net_sale_cash_usd':required,
        'continuous_bid_threshold_before_exit_rounding':continuous_exit_threshold(cost,n,target_roi=target,multiplier=multiplier),
        'first_interior_grid_bid_meeting_target':bid,
        'net_sale_cash_at_threshold_usd':proceeds,
        'net_profit_at_threshold_usd':None if proceeds is None else proceeds-cost,
        'actual_net_roi_at_threshold':None if proceeds is None else proceeds/cost-1,
        'previous_grid_bid':previous,
        'net_sale_cash_at_previous_bid_usd':previous_cash,
        'previous_grid_bid_below_target':None if previous is None else previous_cash < required,
        'same_price_immediate_round_trip_net_roi':net_roi(cost,price,n,precision=precision,multiplier=multiplier),
        'maximum_net_roi_at_one_dollar_settlement':n/cost-1,
    }


def required_win_rate(*, net_gain_fraction, net_loss_fraction):
    """Break-even win rate if EVERY win gains g and EVERY loss loses L.

    These are net returns on equal risk capital, including all fees. This is not
    an estimate of actual win probability or evidence of achievable stop fills.
    Variable gains/losses require their actual conditional means instead.
    """
    g,l = quantity(net_gain_fraction),quantity(net_loss_fraction)
    if g <= 0 or l <= 0:
        raise ValueError('Gain and loss magnitudes must be positive')
    return l/(g+l)


def study():
    prices=['0.20','0.40','0.50','0.55','0.60','0.80','0.90']
    rows=[quote_target_summary(p) for p in prices]
    half_cost=net_buy_cost('0.50',100)
    half_exits=[{'exit_bid':D(b),'net_sale_proceeds_usd':net_sell_proceeds(b,100),
                 'net_roi':net_roi(half_cost,b,100),'three_percent_target_met':target_met(half_cost,b,100)}
                for b in ['0.50','0.53','0.55','0.56']]
    win_rates=[{'net_gain_fraction':TARGET,'net_loss_fraction':D(loss),
                'break_even_win_rate':required_win_rate(net_gain_fraction=TARGET,net_loss_fraction=loss)}
               for loss in ['0.03','0.05','0.06','0.10','0.20','1.00']]
    upper_examples=[quote_target_summary(p) for p in ['0.967','0.968','0.969','0.970','0.990']]
    max_cost_per_contract=D(1)/(1+TARGET)
    with localcontext() as context:
        context.prec=40
        # c=q+.07q(1-q). This ignores entry alignment rounding for the continuous boundary.
        a=D('0.07')
        continuous_entry_ceiling=2*max_cost_per_contract/((1+a)+((1+a)**2-4*a*max_cost_per_contract).sqrt())
    return {
        'assumptions':{
            'scope':'KXBTC15M only. No external exchange price discovery.',
            'hypothetical_calculations_not_live_quotes':True,
            'policy_input':'Take profit once net sale proceeds reach at least +3% on all-in entry cash, regardless of modeled future upside.',
            'contracts_per_example':100,
            'entry_and_exit_fee_type':'taker quadratic',
            'fee_multiplier':'1',
            'taker_coefficient':'0.07',
            'balance_precision_usd':'0.0001',
            'fee_precision_usd':'0.000001',
            'price_range_snapshot_market':'KXBTC15M-26DEC010030-30',
            'price_ranges':CURRENT_PRICE_RANGES,
            'continuous_threshold_note':'Solves the continuous bid using rounded entry cash, but before exit fee/alignment rounding. Grid thresholds use exact cash rounding on both sides.',
            'grid_note':'Interior grid study excludes 0 and 1 endpoints as an availability-conservative choice; the absolute $1 settlement bound is separate.',
            'sources':[
                'https://docs.kalshi.com/getting_started/fee_rounding',
                'https://docs.kalshi.com/getting_started/fixed_point_migration',
                'https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M',
                'https://external-api.kalshi.com/trade-api/v2/markets/KXBTC15M-26DEC010030-30',
            ],
        },
        'profit_target_thresholds':rows,
        'fifty_cent_entry_exit_comparisons':half_exits,
        'loss_budget_break_even_rates':win_rates,
        'payout_ceiling':{
            'maximum_all_in_entry_cost_per_contract_for_three_percent_at_one_dollar_payout':max_cost_per_contract,
            'continuous_maximum_entry_quote_ignoring_entry_rounding':continuous_entry_ceiling,
            'high_price_examples':upper_examples,
            'interpretation':'An all-in entry cost above 1/1.03 cannot earn 3% even with a certain $1 payout. An executable exit bid may impose a stricter bound.',
        },
        'limitations':[
            'This is cash arithmetic, not evidence that +3% targets will be reached, that a strategy has positive expectation, or that quoted size will fill.',
            'A target trigger requires actual executable bid depth for the position size; stale quotes, partial fills, canceled liquidity, latency, and price changes can prevent the modeled cash receipt.',
            'Actual entry cash debits and prior sales must be tracked from fills; multiple fills, inventory additions, reductions, and fee accumulators require a complete cash-flow ledger.',
            'Stopping at a specified loss is not guaranteed. Immediate round-trip fees plus spread may already exceed a nominal 3% loss threshold.',
            'The constant +3% winner / fixed L% loser break-even formula is an illustration. Actual grid-triggered wins can exceed 3%; actual losses can exceed an intended stop.',
            'Fee settings and price_ranges are market metadata, not permanent constants. Refresh them before using any arithmetic for a different market.',
            'There is no optimal-policy claim and no automated execution in this module.',
        ],
    }


def arithmetic_checks(payload):
    rows=payload['profit_target_thresholds']
    expected={'0.20':'0.2300','0.40':'0.4500','0.50':'0.5600','0.55':'0.6100',
              '0.60':'0.6600','0.80':'0.8500','0.90':'0.9380'}
    for row in rows:
        assert row['first_interior_grid_bid_meeting_target']==D(expected[str(row['entry_price'])])
        assert row['net_sale_cash_at_threshold_usd']>=row['required_net_sale_cash_usd']
        assert row['previous_grid_bid_below_target'] is True
        assert row['actual_net_roi_at_threshold']>=TARGET
    cost=net_buy_cost('0.50',100)
    assert cost==D('51.7500')
    assert net_sell_proceeds('0.53',100)==D('51.2563')
    assert net_sell_proceeds('0.55',100)==D('53.2675')
    assert net_sell_proceeds('0.56',100)==D('54.2752')
    assert not target_met(cost,'0.55',100)
    assert target_met(cost,'0.56',100)
    assert required_win_rate(net_gain_fraction='.03',net_loss_fraction='.03')==D('.5')
    assert required_win_rate(net_gain_fraction='.03',net_loss_fraction='.05')==D('.625')
    # A 96.9c entry fails the +3% target even at a theoretical $1 sale/payout.
    too_expensive=net_buy_cost('.969',100)
    assert too_expensive*D('1.03')>100
    assert not target_met(too_expensive,'1',100)
    assert continuous_exit_threshold(too_expensive,100) is None


if __name__=='__main__':
    report=study()
    arithmetic_checks(report)
    output=Path(__file__).resolve().parent/'results'
    output.mkdir(exist_ok=True)
    serialized=json.dumps(report,indent=2,default=lambda x:format(x,'f') if isinstance(x,Decimal) else str(x))+'\n'
    (output/'profit_target_math.json').write_text(serialized)
    print(serialized,end='')
