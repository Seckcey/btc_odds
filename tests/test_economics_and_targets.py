"""Verification tests for Kalshi exact fee rounding, dynamic grids, depth execution, and 3% target fixtures."""

from decimal import Decimal
import pytest

from kalshi_btc_lab.economics import (
    OrderFeeAccumulator,
    PositionEpisodeLedger,
    audit_entry_friction,
    continuous_exit_threshold,
    expand_price_grid,
    minimum_exit_grid_bid,
    net_buy_cost,
    net_sell_proceeds,
    snap_price_to_grid,
    walk_book_to_buy,
    walk_book_to_sell,
)

D = Decimal


def test_section3_numerical_regression_fixtures() -> None:
    # 100 contracts, standard 0.07 quadratic taker fee, direct precision $0.0001
    cost_50 = net_buy_cost("0.50", 100)
    assert cost_50 == D("51.7500")

    sell_53 = net_sell_proceeds("0.53", 100)
    assert sell_53 == D("51.2563")
    roi_53 = (sell_53 - cost_50) / cost_50
    assert abs(roi_53 - D("-0.009540")) < D("0.00001")

    sell_55 = net_sell_proceeds("0.55", 100)
    assert sell_55 == D("53.2675")
    roi_55 = (sell_55 - cost_50) / cost_50
    assert D("0.02932") < roi_55 < D("0.02933")
    assert sell_55 < cost_50 * D("1.03")

    sell_56 = net_sell_proceeds("0.56", 100)
    assert sell_56 == D("54.2752")
    roi_56 = (sell_56 - cost_50) / cost_50
    assert D("0.04879") < roi_56 < D("0.04880")
    assert sell_56 >= cost_50 * D("1.03")
    assert minimum_exit_grid_bid(cost_50, 100) == D("0.5600")

    # Same-price immediate round trip at $0.50 -> $48.25 vs $51.75 (-6.7633%)
    sell_50 = net_sell_proceeds("0.50", 100)
    assert sell_50 == D("48.2500")
    same_roi = (sell_50 - cost_50) / cost_50
    assert D("-0.06764") < same_roi < D("-0.06763")

    # $0.969 entry on 100 contracts -> $97.1103 -> unreachable even at $1.00 settlement
    cost_969 = net_buy_cost("0.969", 100)
    assert cost_969 == D("97.1103")
    assert cost_969 * D("1.03") > D("100")
    assert continuous_exit_threshold(cost_969, 100) is None
    assert minimum_exit_grid_bid(cost_969, 100, include_payout_endpoints=True) is None


def test_single_contract_buy_ceiling_vs_sell_floor() -> None:
    assert net_buy_cost("0.55", 1, precision="0.0001") == D("0.5674")
    assert net_sell_proceeds("0.55", 1, precision="0.0001") == D("0.5326")
    assert net_buy_cost("0.55", 1, precision="0.01") == D("0.57")
    assert net_sell_proceeds("0.55", 1, precision="0.01") == D("0.53")


def test_fee_accumulator_partial_fill_convergence() -> None:
    # Kalshi docs FCM-cleared single fill example ($0.01 precision, 1 contract at $0.055)
    acc_doc = OrderFeeAccumulator(balance_precision="0.01")
    f_doc = acc_doc.apply_fill(side_action="buy", price="0.055", contracts=1)
    assert f_doc.trade_fee == D("0.003639")
    assert f_doc.aligned_change == D("-0.06")
    assert f_doc.rounding_fee == D("0.001361")
    assert f_doc.net_fee == D("0.005000")

    # 4 partial fills of 1 contract at $0.55 ($0.01 grid) must match 1 fill of 4 contracts ($2.27)
    acc = OrderFeeAccumulator(balance_precision="0.01")
    fills = [acc.apply_fill(side_action="buy", price="0.55", contracts=1) for _ in range(4)]
    total_debit = sum((-f.cash_delta for f in fills), D("0"))
    assert fills[3].rebate == D("0.01")
    assert total_debit == net_buy_cost("0.55", 4, precision="0.01") == D("2.27")
    assert all(f.net_fee >= D("0") for f in fills)


def test_dynamic_price_ranges_and_changing_tick_grids() -> None:
    tapered_grid = expand_price_grid()
    assert D("0.0010") in tapered_grid
    assert D("0.0990") in tapered_grid
    assert D("0.1050") not in tapered_grid
    assert D("0.9690") in tapered_grid

    half_cent_ranges = [
        {"start": "0.0000", "end": "0.1000", "step": "0.0010"},
        {"start": "0.1000", "end": "0.9000", "step": "0.0050"},
        {"start": "0.9000", "end": "1.0000", "step": "0.0010"},
    ]
    assert snap_price_to_grid("0.5550", half_cent_ranges)
    assert not snap_price_to_grid("0.5550", None)
    cost_50 = net_buy_cost("0.50", 100)
    # On a $0.005 center grid, $0.5550 yields net > $53.3025? Let's verify exact target bid:
    bid_half = minimum_exit_grid_bid(cost_50, 100, price_ranges=half_cent_ranges)
    assert bid_half == D("0.5550")
    assert net_sell_proceeds("0.5550", 100) >= cost_50 * D("1.03")


def test_depth_walking_and_insufficient_depth_rejection() -> None:
    asks = [(D("0.50"), D("60")), (D("0.52"), D("100"))]
    buy_q = walk_book_to_buy(asks, 100)
    assert buy_q.fully_fillable is True
    assert buy_q.levels_consumed == 2
    assert buy_q.worst_fill_price == D("0.52")
    assert buy_q.gross_usd == D("50.80")

    thin_bids = [(D("0.56"), D("40")), (D("0.55"), D("30"))]
    sell_q = walk_book_to_sell(thin_bids, 100)
    assert sell_q.fully_fillable is False
    assert sell_q.fillable_qty == D("70")

    # Friction audit flags insufficient depth even if best bid is above target price
    audit = audit_entry_friction(
        side="yes",
        asks_ascending=asks,
        bids_descending=thin_bids,
        contracts=100,
    )
    assert audit["eligible_for_study_entry"] is False
    assert "insufficient_bid_depth_for_immediate_exit" in audit["ineligible_reasons"]


def test_partial_exit_and_addition_episode_accounting_preserves_original_cost() -> None:
    ledger = PositionEpisodeLedger(episode_id="ep-1", ticker="KXBTC15M-TEST-00", side="yes")
    ledger.record_buy_fill(price="0.50", contracts=100)
    assert ledger.committed_cash_usd == D("51.7500")

    # Partial exit of 40 contracts at $0.56 -> retains original C = 51.7500
    ledger.record_sell_fill(price="0.56", contracts=40)
    assert ledger.committed_cash_usd == D("51.7500")
    assert ledger.open_quantity == D("60")
    # Remaining 60 at $0.54 is below 1.03 * 51.75 (53.0667 < 53.3025), whereas at $0.55 total R >= 1.03 * 51.75
    eval_54 = ledger.evaluate_liquidation([(D("0.54"), D("200"))])
    assert eval_54["target_met"] is False
    eval_55 = ledger.evaluate_liquidation([(D("0.55"), D("200"))])
    assert eval_55["target_met"] is True

    # Adding 50 contracts at $0.40 increases C and open quantity without erasing prior history
    ledger.record_buy_fill(price="0.40", contracts=50)
    assert ledger.committed_cash_usd > D("51.7500")
    assert ledger.open_quantity == D("110")

    with pytest.raises(ValueError):
        ledger.record_sell_fill(price="0.50", contracts=200)


def test_audit_entry_friction_grid_cache_speed_and_subpenny_accuracy() -> None:
    import time

    asks = [(D("0.9200"), D("300"))]
    bids = [(D("0.9190"), D("300"))]
    t0 = time.perf_counter()
    res = None
    for _ in range(1000):
        res = audit_entry_friction(side="yes", asks_ascending=asks, bids_descending=bids, contracts=100)
    elapsed = time.perf_counter() - t0
    assert res is not None
    assert res["eligible_for_study_entry"] is True
    assert res["first_qualifying_grid_bid"] == "0.9560"
    assert res["ticks_above_best_bid"] == 37
    assert elapsed < 0.35, f"1000 audit_entry_friction calls took {elapsed:.3f}s (expected < 0.35s)"

