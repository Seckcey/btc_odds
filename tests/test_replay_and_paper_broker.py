"""Tests for Phase B causal features, paper broker state machine, and deterministic L2 replay."""

from decimal import Decimal
from pathlib import Path
import pytest

from kalshi_btc_lab.features import PointInTimeFeatureBuilder, verified_prior_outcome_streak
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.paper_broker import PaperBroker
from kalshi_btc_lab.replay import (
    ReplayProtocol,
    assert_not_candle_dataset,
    get_cached_or_run_replay,
    replay_market_window,
    run_recorded_l2_replay,
)
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter

D = Decimal


def _book(ticker: str, ts: str, yes_bid: str, yes_sz: str, no_bid: str, no_sz: str) -> OrderBookState:
    return OrderBookState.from_rest_payload(
        ticker,
        {"orderbook_fp": {"yes_dollars": [[yes_bid, yes_sz]], "no_dollars": [[no_bid, no_sz]]}},
        received_at_utc=ts,
    )


def test_causal_features_exclude_future_and_unsettled_prior_markets() -> None:
    ticker = "KXBTC15M-26DEC011800-00"
    market_meta = {
        "ticker": ticker,
        "open_time": "2026-12-01T22:45:00Z",
        "close_time": "2026-12-01T23:00:00Z",
    }
    b1 = _book(ticker, "2026-12-01T22:46:00Z", "0.4900", "200.00", "0.5000", "200.00")
    b2 = _book(ticker, "2026-12-01T22:46:20Z", "0.5000", "200.00", "0.4900", "200.00")
    b_future = _book(ticker, "2026-12-01T22:47:00Z", "0.9000", "200.00", "0.0900", "200.00")

    trades = [
        {"received_at_utc": "2026-12-01T22:46:10Z", "count_fp": "15.00", "taker_side": "yes"},
        {"received_at_utc": "2026-12-01T22:48:00Z", "count_fp": "999.00", "taker_side": "no"},
    ]
    prior = [
        {
            "ticker": "KXBTC15M-26DEC011730-30",
            "close_time": "2026-12-01T22:30:00Z",
            "settlement_ts": "2026-12-01T22:30:06Z",
            "result": "yes",
        },
        {
            "ticker": "KXBTC15M-26DEC011745-45",
            "close_time": "2026-12-01T22:45:00Z",
            # Settled AFTER our decision_utc -> must NOT be counted!
            "settlement_ts": "2026-12-01T22:46:25Z",
            "result": "no",
        },
    ]

    streak = verified_prior_outcome_streak(prior, decision_utc="2026-12-01T22:46:20Z")
    assert streak["streak"] == 1
    assert streak["excluded_unsettled"] == 1

    feat = PointInTimeFeatureBuilder.extract(
        market_meta=market_meta,
        current_book=b2,
        decision_utc="2026-12-01T22:46:20Z",
        book_history=[
            ("2026-12-01T22:46:00Z", b1),
            ("2026-12-01T22:46:20Z", b2),
            ("2026-12-01T22:47:00Z", b_future),
        ],
        recent_trades=trades,
        prior_settled_markets=prior,
    )
    assert feat["trade_volume_30s"] == "15.00"
    assert feat["yes_mid"] == 0.505
    assert feat["verified_prior_streak"] == 1
    assert feat["excluded_unsettled_prior_markets"] == 1


def test_paper_broker_idempotency_haircut_and_sequence_gap_hold() -> None:
    ticker = "KXBTC15M-26DEC011800-00"
    broker = PaperBroker(
        experiment_id="exp-test",
        initial_cash_usd=D("500.0000"),
        execution_latency_ms=500,
        order_timeout_ms=3000,
        depth_haircut_fraction=D("0.50"),
    )

    intent1 = broker.submit_order_intent(
        intent_id="intent-1",
        episode_id="ep-1",
        ticker=ticker,
        side="yes",
        side_action="buy",
        quantity=100,
        submitted_at_utc="2026-12-01T22:46:00.000000Z",
        limit_price="0.5000",
        reason="test_entry",
    )
    # Re-submitting same intent_id is idempotent
    intent_dup = broker.submit_order_intent(
        intent_id="intent-1",
        episode_id="ep-1",
        ticker=ticker,
        side="yes",
        side_action="buy",
        quantity=100,
        submitted_at_utc="2026-12-01T22:46:00.000000Z",
        limit_price="0.5000",
        reason="test_entry",
    )
    assert intent_dup is intent1
    assert broker.orders_submitted_count == 1
    assert broker.reserved_cash_usd == D("51.7500")

    # Duplicate different intent on same active buy episode must be refused
    with pytest.raises(ValueError):
        broker.submit_order_intent(
            intent_id="intent-2",
            episode_id="ep-1",
            ticker=ticker,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-01T22:46:00.100000Z",
            limit_price="0.5000",
            reason="dup",
        )

    # Arrival before latency due does not fill
    b_early = _book(ticker, "2026-12-01T22:46:00.200000Z", "0.4900", "200.00", "0.5000", "200.00")
    assert broker.on_book_arrival(b_early, "2026-12-01T22:46:00.200000Z") == []
    assert intent1.state == "pending"

    # Sequence-gap degraded book holds order pending without filling
    b_gap = OrderBookState(ticker=ticker, source_mode="ws_stream", degraded_gap_detected=True, gap_reason="gap")
    assert broker.on_book_arrival(b_gap, "2026-12-01T22:46:01.000000Z") == []
    assert intent1.state == "pending"

    # Usable book with 120 resting contracts -> 50% haircut gives 60 fill (partial fill)
    b_partial = _book(ticker, "2026-12-01T22:46:01.500000Z", "0.4900", "200.00", "0.5000", "120.00")
    broker.on_book_arrival(b_partial, "2026-12-01T22:46:01.500000Z")
    assert intent1.state == "partially_filled"
    assert intent1.filled_qty == D("60.00")
    assert broker.episodes["ep-1"].open_quantity == D("60.00")


def test_replay_rejects_candles_and_stop_loss_trap_and_simulates_latency(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ReplayProtocol(name="bad_symmetric", loss_stop_net_roi=D("-0.03"), max_entry_drag=D("0.04"))

    with pytest.raises(ValueError):
        assert_not_candle_dataset([{"ticker": "KXBTC15M-1", "yes_bid_close": "0.50", "executable_certifiable": 0}])

    ticker = "KXBTC15M-26DEC011800-00"
    market_meta = {
        "ticker": ticker,
        "open_time": "2026-12-01T22:45:00Z",
        "close_time": "2026-12-01T23:00:00Z",
        "settlement_ts": "2026-12-01T23:00:05Z",
        "status": "settled",
        "result": "yes",
    }
    # Entry at YES ask $0.60 (no_bid $0.40) -> C = $61.6800 (drag 7.09%); NO ask $0.41 has 10.24% drag > 9.5%.
    # Target triggers at YES bid $0.66, arrival 1s later fills at $0.67!
    snapshots = [
        ("2026-12-01T22:46:00Z", _book(ticker, "2026-12-01T22:46:00Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-01T22:46:01Z", _book(ticker, "2026-12-01T22:46:01Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-01T22:46:10Z", _book(ticker, "2026-12-01T22:46:10Z", "0.6200", "300.00", "0.3700", "300.00")),
        ("2026-12-01T22:46:20Z", _book(ticker, "2026-12-01T22:46:20Z", "0.6600", "300.00", "0.3300", "300.00")),
        ("2026-12-01T22:46:21Z", _book(ticker, "2026-12-01T22:46:21Z", "0.6700", "300.00", "0.3200", "300.00")),
    ]
    proto = ReplayProtocol(name="test_500ms", execution_latency_ms=500)
    outcome = replay_market_window(market_meta=market_meta, snapshots=snapshots, protocol=proto)
    assert outcome["completed"] is True
    assert outcome["exit_reason"] == "target_3pct"
    assert outcome["committed_cash_usd"] == "61.6800"
    assert Decimal(outcome["net_pnl_usd"]) > D("3.50")

    # End-to-end store + raw JSONL replay pipeline
    store = OperationalStore(tmp_path / "lab.sqlite3")
    raw = RawEventWriter(tmp_path / "raw", "r-sess")
    try:
        store.upsert_markets([{**market_meta, "source_kind": "live_collector", "anomaly_flags_json": "[]"}])
        store.insert_book_observation(
            {
                "session_id": "r-sess",
                "ticker": ticker,
                "source_mode": "rest_snapshot",
                "received_at_utc": "2026-12-01T22:46:00Z",
                "assembled_at_utc": "2026-12-01T22:46:00Z",
                "usable": True,
                "crossed_book": False,
                "degraded_gap_detected": False,
                "exchange_ts_available": False,
            }
        )
        for ts, bk in snapshots:
            raw.append(
                stream="orderbook_rest",
                ticker=ticker,
                received_at_utc=ts,
                payload={
                    "data": {
                        "orderbook_fp": {
                            "yes_dollars": [[format(p, "f"), format(s, "f")] for p, s in bk.yes_bids.items()],
                            "no_dollars": [[format(p, "f"), format(s, "f")] for p, s in bk.no_bids.items()],
                        }
                    }
                },
            )
        summary = run_recorded_l2_replay(store=store, raw_dir=tmp_path / "raw")
        assert summary["settled_l2_markets_available"] == 1
        assert summary["minute_candles_excluded"] is True
        assert summary["protocols"][0]["target_hits"] == 1
    finally:
        store.close()


def test_incremental_replay_cache_matches_uncached_and_serves_fast(tmp_path: Path) -> None:
    ticker = "KXBTC15M-26DEC011800-00"
    market_meta = {
        "ticker": ticker,
        "open_time": "2026-12-01T22:45:00Z",
        "close_time": "2026-12-01T23:00:00Z",
        "settlement_ts": "2026-12-01T23:00:05Z",
        "status": "settled",
        "result": "yes",
    }
    snapshots = [
        ("2026-12-01T22:46:00Z", _book(ticker, "2026-12-01T22:46:00Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-01T22:46:01Z", _book(ticker, "2026-12-01T22:46:01Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-01T22:46:10Z", _book(ticker, "2026-12-01T22:46:10Z", "0.6200", "300.00", "0.3700", "300.00")),
        ("2026-12-01T22:46:20Z", _book(ticker, "2026-12-01T22:46:20Z", "0.6600", "300.00", "0.3300", "300.00")),
        ("2026-12-01T22:46:21Z", _book(ticker, "2026-12-01T22:46:21Z", "0.6700", "300.00", "0.3200", "300.00")),
    ]
    store = OperationalStore(tmp_path / "lab.sqlite3")
    raw = RawEventWriter(tmp_path / "raw", "r-cache")
    cache_dir = tmp_path / "parquet"
    try:
        store.upsert_markets([{**market_meta, "source_kind": "live_collector", "anomaly_flags_json": "[]"}])
        store.insert_public_trades(
            [
                {
                    "trade_id": "t-1",
                    "ticker": ticker,
                    "created_time": "2026-12-01T22:45:50Z",
                    "received_at_utc": "2026-12-01T22:45:50Z",
                    "count_fp": "12.00",
                    "yes_price_dollars": "0.59",
                    "no_price_dollars": "0.41",
                    "taker_side": "yes",
                },
                {
                    "trade_id": "t-2",
                    "ticker": ticker,
                    "created_time": "2026-12-01T22:46:10Z",
                    "received_at_utc": "2026-12-01T22:46:10Z",
                    "count_fp": "99.00",
                    "yes_price_dollars": "0.63",
                    "no_price_dollars": "0.37",
                    "taker_side": "yes",
                },
            ],
            source_mode="rest_trades",
        )
        for ts, bk in snapshots:
            raw.append(
                stream="orderbook_rest",
                ticker=ticker,
                received_at_utc=ts,
                payload={
                    "data": {
                        "orderbook_fp": {
                            "yes_dollars": [[format(p, "f"), format(s, "f")] for p, s in bk.yes_bids.items()],
                            "no_dollars": [[format(p, "f"), format(s, "f")] for p, s in bk.no_bids.items()],
                        }
                    }
                },
            )

        uncached = run_recorded_l2_replay(store=store, raw_dir=tmp_path / "raw")
        cached_1 = run_recorded_l2_replay(store=store, raw_dir=tmp_path / "raw", cache_dir=cache_dir)
        assert (cache_dir / "replay_summary.json").exists()
        assert (cache_dir / "replay_outcomes_cache.json").exists()
        assert cached_1["protocols"] == uncached["protocols"]

        # Second call hits outcomes cache cleanly; get_cached_or_run_replay returns summary directly
        cached_2 = run_recorded_l2_replay(store=store, raw_dir=tmp_path / "raw", cache_dir=cache_dir)
        assert cached_2["protocols"] == uncached["protocols"]

        served = get_cached_or_run_replay(store=store, raw_dir=tmp_path / "raw", cache_dir=cache_dir)
        assert served["generated_at_utc"] == cached_2["generated_at_utc"]
        assert served["protocols"] == uncached["protocols"]
    finally:
        store.close()


def test_replay_retries_expired_exit_order_instead_of_stranding_to_settlement() -> None:
    ticker = "KXBTC15M-26DEC042230-30"
    market_meta = {
        "ticker": ticker,
        "open_time": "2026-12-05T03:15:00Z",
        "close_time": "2026-12-05T03:30:00Z",
        "settlement_ts": "2026-12-05T03:30:05Z",
        "status": "settled",
        "result": "no",
    }
    gap_book = OrderBookState(
        ticker=ticker,
        source_mode="rest_snapshot",
        degraded_gap_detected=True,
        gap_reason="transient_empty",
    )
    snapshots = [
        ("2026-12-05T03:15:10Z", _book(ticker, "2026-12-05T03:15:10Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-05T03:15:11Z", _book(ticker, "2026-12-05T03:15:11Z", "0.5900", "300.00", "0.4000", "300.00")),
        # Stop-loss triggers at $0.48
        ("2026-12-05T03:15:20Z", _book(ticker, "2026-12-05T03:15:20Z", "0.4800", "300.00", "0.5100", "300.00")),
        # Unusable books outlast the 3s order_timeout_ms so first exit intent expires
        ("2026-12-05T03:15:22Z", gap_book),
        ("2026-12-05T03:15:24Z", gap_book),
        # Usable books return -> replay must submit a fresh exit intent and fill instead of riding to $0.00!
        ("2026-12-05T03:15:26Z", _book(ticker, "2026-12-05T03:15:26Z", "0.4800", "300.00", "0.5100", "300.00")),
        ("2026-12-05T03:15:27Z", _book(ticker, "2026-12-05T03:15:27Z", "0.4800", "300.00", "0.5100", "300.00")),
    ]
    proto = ReplayProtocol(name="test_retry_exit", execution_latency_ms=250)
    outcome = replay_market_window(market_meta=market_meta, snapshots=snapshots, protocol=proto)
    assert outcome["completed"] is True
    assert outcome["exit_reason"] == "loss_stop"
    assert Decimal(outcome["net_return"]) > D("-0.30")


def test_replay_ignores_transient_unusable_book_for_stop_loss_evaluation() -> None:
    ticker = "KXBTC15M-26DEC042245-45"
    market_meta = {
        "ticker": ticker,
        "open_time": "2026-12-05T03:30:00Z",
        "close_time": "2026-12-05T03:45:00Z",
        "settlement_ts": "2026-12-05T03:45:05Z",
        "status": "settled",
        "result": "yes",
    }
    empty_book = OrderBookState(ticker=ticker, source_mode="rest_snapshot")
    snapshots = [
        ("2026-12-05T03:30:10Z", _book(ticker, "2026-12-05T03:30:10Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-05T03:30:11Z", _book(ticker, "2026-12-05T03:30:11Z", "0.5900", "300.00", "0.4000", "300.00")),
        # Transient empty book must NOT trigger a phantom -100% loss_stop!
        ("2026-12-05T03:30:15Z", empty_book),
        ("2026-12-05T03:30:20Z", _book(ticker, "2026-12-05T03:30:20Z", "0.6600", "300.00", "0.3300", "300.00")),
        ("2026-12-05T03:30:21Z", _book(ticker, "2026-12-05T03:30:21Z", "0.6700", "300.00", "0.3200", "300.00")),
    ]
    proto = ReplayProtocol(name="test_unusable_hold", execution_latency_ms=250)
    outcome = replay_market_window(market_meta=market_meta, snapshots=snapshots, protocol=proto)
    assert outcome["completed"] is True
    assert outcome["exit_reason"] == "target_3pct"
    assert Decimal(outcome["net_pnl_usd"]) > D("0")

