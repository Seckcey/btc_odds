"""Tests for Phase C baseline models, deterministic coordinator, mechanical +3% exit, and reentry guards."""

from decimal import Decimal
from pathlib import Path
import pytest

from kalshi_btc_lab.coordinator import (
    EXP_MULTI_ROUNDTRIP,
    EXP_SINGLE_ENTRY,
    CoordinatorPolicy,
    StrategyCoordinator,
)
from kalshi_btc_lab.models import MatchedPathTableModel, SettlementContextModel
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.storage import OperationalStore

D = Decimal


def _book(ticker: str, ts: str, yes_bid: str, yes_sz: str, no_bid: str, no_sz: str) -> OrderBookState:
    return OrderBookState.from_rest_payload(
        ticker,
        {"orderbook_fp": {"yes_dollars": [[yes_bid, yes_sz]], "no_dollars": [[no_bid, no_sz]]}},
        received_at_utc=ts,
    )


def _seed_positive_analogues(n_markets: int = 55) -> MatchedPathTableModel:
    records = []
    for i in range(n_markets):
        is_win = i < (n_markets - 3)
        records.append(
            {
                "ticker": f"KXBTC15M-HIST-{i:03d}",
                "close_time_utc": f"2026-11-{(i % 28) + 1:02d}T12:00:00Z",
                "bucket_key": ("early_600p", "midhigh_060_080", "tight_le01", "flat"),
                "exit_reason": "target_3pct" if is_win else "loss_stop",
                "net_return": 0.05 if is_win else -0.14,
            }
        )
    return MatchedPathTableModel(records)


def test_coordinator_policy_rejects_symmetric_stop_trap() -> None:
    with pytest.raises(ValueError):
        CoordinatorPolicy(experiment_id=EXP_SINGLE_ENTRY, loss_stop_net_roi=D("-0.03"), max_entry_drag=D("0.04"))


def test_settlement_context_reports_unavailable_without_brti() -> None:
    res = SettlementContextModel.evaluate(None)
    assert res["available"] is False
    assert res["reason"] == "brti_stream_not_connected"


def test_coordinator_waits_during_warmup_without_sufficient_analogues(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        coord = StrategyCoordinator(store=store)
        ticker = "KXBTC15M-26DEC011800-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-01T22:45:00Z",
            "close_time": "2026-12-01T23:00:00Z",
        }
        bk = _book(ticker, "2026-12-01T22:46:00Z", "0.5900", "300.00", "0.4000", "300.00")
        decision = coord.evaluate_live_tick(market_meta=mkt, book=bk, decision_utc="2026-12-01T22:46:00Z")
        assert decision["action"] == "WAIT"
        assert "warming_up_l2_analogues" in decision["skip_reason"]
        assert store.get_counters()["model_evaluations"] == 1
        assert store.get_counters()["orders_submitted"] == 0
    finally:
        store.close()


def test_coordinator_enters_and_mechanically_exits_at_3pct_and_enforces_reentry_guard(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        model = _seed_positive_analogues(55)
        policy = CoordinatorPolicy(
            experiment_id=EXP_MULTI_ROUNDTRIP,
            allow_reentry=True,
            reentry_cooldown_seconds=60,
        )
        coord = StrategyCoordinator(store=store, policy=policy, path_model=model, execution_latency_ms=250)
        ticker = "KXBTC15M-26DEC011800-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-01T22:45:00Z",
            "close_time": "2026-12-01T23:00:00Z",
        }

        # 1. Eligible entry at YES ask $0.60 (no_bid $0.40 -> C = $61.6800)
        d1 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:00Z", "0.5900", "300.00", "0.4000", "300.00"),
            decision_utc="2026-12-01T22:46:00Z",
        )
        assert d1["action"] == "ENTER"
        assert d1["side"] == "yes"

        # 2. Arrival 1s later fills entry order -> HOLD
        d2 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:01Z", "0.5900", "300.00", "0.4000", "300.00"),
            decision_utc="2026-12-01T22:46:01Z",
        )
        assert d2["action"] == "HOLD"

        # 3. Bid reaches $0.66 (+3% net target met) -> mechanical EXIT immediately!
        d3 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:15Z", "0.6600", "300.00", "0.3300", "300.00"),
            decision_utc="2026-12-01T22:46:15Z",
        )
        assert d3["action"] == "EXIT"
        assert d3["skip_reason"] == "mechanical_3pct_net_target"

        # 4. Arrival 1s later fills exit order -> episode completed, cooldown active
        d4 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:16Z", "0.6600", "300.00", "0.3300", "300.00"),
            decision_utc="2026-12-01T22:46:16Z",
        )
        assert d4["action"] == "WAIT"
        assert d4["skip_reason"] == "reentry_cooldown_active"

        # 5. After cooldown expires (61s later), identical YES ask ($0.6700) is blocked by unchanged-signal guard
        d5 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:47:20Z", "0.6600", "300.00", "0.3300", "300.00"),
            decision_utc="2026-12-01T22:47:20Z",
        )
        assert d5["action"] == "WAIT"
        assert d5["skip_reason"] == "reentry_blocked_unchanged_signal"

        assert store.get_counters()["completed_position_episodes"] == 1
        assert store.get_counters()["model_evaluations"] == 5
        assert store.get_counters()["orders_submitted"] == 2
        assert store.get_counters()["fills_recorded"] == 2
    finally:
        store.close()


def test_coordinator_holds_during_transient_unusable_book_without_false_loss_exit(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        model = _seed_positive_analogues(55)
        coord = StrategyCoordinator(store=store, path_model=model, execution_latency_ms=250)
        ticker = "KXBTC15M-26DEC011800-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-01T22:45:00Z",
            "close_time": "2026-12-01T23:00:00Z",
        }
        d1 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:00Z", "0.5900", "300.00", "0.4000", "300.00"),
            decision_utc="2026-12-01T22:46:00Z",
        )
        assert d1["action"] == "ENTER"

        d2 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-01T22:46:01Z", "0.5900", "300.00", "0.4000", "300.00"),
            decision_utc="2026-12-01T22:46:01Z",
        )
        assert d2["action"] == "HOLD"

        empty_book = OrderBookState(ticker=ticker, source_mode="rest_snapshot")
        d3 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=empty_book,
            decision_utc="2026-12-01T22:46:03Z",
        )
        assert d3["action"] == "HOLD"
        assert d3["skip_reason"] == "no_bid_liquidity_holding"

        gap_book = OrderBookState(
            ticker=ticker,
            source_mode="rest_snapshot",
            degraded_gap_detected=True,
            gap_reason="transient_gap",
        )
        d4 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=gap_book,
            decision_utc="2026-12-01T22:46:04Z",
        )
        assert d4["action"] == "HOLD"
        assert d4["skip_reason"] == "unusable_or_crossed_book_holding"
        assert store.get_counters()["orders_submitted"] == 1
    finally:
        store.close()

