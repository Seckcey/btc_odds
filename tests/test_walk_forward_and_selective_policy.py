"""TDD tests for unfilled-order cleanup, quiet-regime causal features, selective sub-penny theta policy, and walk-forward calibration."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import pytest

from kalshi_btc_lab.coordinator import (
    CALM_THETA_SELECTIVE_POLICY,
    EXP_SUBPENNY_CALM_THETA,
    StrategyCoordinator,
)
from kalshi_btc_lab.features import PointInTimeFeatureBuilder
from kalshi_btc_lab.models import MatchedPathTableModel
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.paper_broker import PaperBroker
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.walk_forward import (
    get_cached_or_run_walk_forward,
    run_walk_forward_study,
)

D = Decimal


def _book(ticker: str, ts: str, yes_bid: str, yes_sz: str, no_bid: str, no_sz: str) -> OrderBookState:
    return OrderBookState.from_rest_payload(
        ticker,
        {"orderbook_fp": {"yes_dollars": [[yes_bid, yes_sz]], "no_dollars": [[no_bid, no_sz]]}},
        received_at_utc=ts,
    )


def test_paper_broker_cancels_episode_immediately_when_buy_order_expires_unfilled() -> None:
    ticker = "KXBTC15M-26DEC050000-00"
    broker = PaperBroker(
        experiment_id="exp-unfilled",
        initial_cash_usd=D("1000.0000"),
        execution_latency_ms=250,
        order_timeout_ms=3000,
    )
    order = broker.submit_order_intent(
        intent_id="buy-1",
        episode_id="ep-unfilled-1",
        ticker=ticker,
        side="yes",
        side_action="buy",
        quantity=100,
        submitted_at_utc="2026-12-05T00:08:00.000000Z",
        limit_price="0.9200",
        reason="test_limit",
    )
    assert broker.reserved_cash_usd > D("0")
    assert broker.open_episode_for_ticker(ticker) is not None

    # Ask moves to $0.9250 (no_bid = $0.0750) past 3000ms timeout -> 0 contracts filled
    late_book = _book(ticker, "2026-12-05T00:08:04.000000Z", "0.9220", "500.00", "0.0750", "500.00")
    broker.on_book_arrival(late_book, "2026-12-05T00:08:04.000000Z")

    assert order.state == "expired_unfilled"
    assert broker.reserved_cash_usd == D("0")
    assert broker.episode_meta["ep-unfilled-1"]["state"] == "cancelled_unfilled"
    assert broker.open_episode_for_ticker(ticker) is None
    assert broker.completed_episodes_count == 0


def test_causal_quiet_regime_and_falling_knife_features_never_leak_future_books() -> None:
    ticker = "KXBTC15M-26DEC050015-15"
    mkt = {
        "ticker": ticker,
        "open_time": "2026-12-05T00:00:00Z",
        "close_time": "2026-12-05T00:15:00Z",
    }
    base_dt = datetime(2026, 12, 5, 0, 9, 0, tzinfo=timezone.utc)
    hist = []
    for i in range(15):
        ts = (base_dt + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # YES bid 0.9190, NO bid 0.0780 -> YES ask 0.9220, mid 0.9205
        hist.append((ts, _book(ticker, ts, "0.9190", "450.00", "0.0780", "450.00")))

    dec_utc = hist[-1][0]  # 00:09:56Z
    # Future spike to 0.9850 and crash to 0.4000 AFTER dec_utc (must be ignored!)
    hist.append(("2026-12-05T00:10:02Z", _book(ticker, "2026-12-05T00:10:02Z", "0.9850", "500.00", "0.0100", "500.00")))
    hist.append(("2026-12-05T00:10:06Z", _book(ticker, "2026-12-05T00:10:06Z", "0.4000", "500.00", "0.5900", "500.00")))

    feat = PointInTimeFeatureBuilder.extract(
        market_meta=mkt,
        current_book=hist[14][1],
        decision_utc=dec_utc,
        book_history=hist,
    )
    assert feat["usable_books_60s"] == 15
    assert feat["quote_mid_vol_60s"] == 0.0
    assert feat["dip_from_60s_high_yes"] == 0.0
    assert feat["max_yes_bid_window"] == 0.919
    assert feat["top3_bid_depth_yes"] == 450.0


def test_selective_calm_theta_coordinator_gates_and_unfilled_retry(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        # Seed 35 winning sub-penny calm analogues
        records = []
        for i in range(35):
            records.append(
                {
                    "ticker": f"KXBTC15M-HIST-{i:03d}",
                    "close_time_utc": f"2026-12-01T{(i % 20):02d}:15:00Z",
                    "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
                    "exit_reason": "target_3pct" if i < 33 else "loss_stop",
                    "net_return": 0.033 if i < 33 else -0.21,
                }
            )
        model = MatchedPathTableModel(records)
        coord = StrategyCoordinator(
            store=store,
            policy=CALM_THETA_SELECTIVE_POLICY,
            path_model=model,
            execution_latency_ms=250,
        )
        ticker = "KXBTC15M-26DEC050100-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-05T01:00:00Z",
            "close_time": "2026-12-05T01:15:00Z",
        }

        # 1. Early $0.50 book -> blocked by timing / price band
        d_early = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, "2026-12-05T01:02:00Z", "0.4900", "500.00", "0.5000", "500.00"),
            decision_utc="2026-12-05T01:02:00Z",
        )
        assert d_early["action"] == "WAIT"

        # 2. Feed 12 quiet ticks in final 6 minutes ($0.9220 YES ask, $0.9190 YES bid, spread $0.0030, depth 500)
        base_dt = datetime(2026, 12, 5, 1, 8, 30, tzinfo=timezone.utc)
        last_dec = None
        for i in range(13):
            ts = (base_dt + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            last_dec = coord.evaluate_live_tick(
                market_meta=mkt,
                book=_book(ticker, ts, "0.9190", "500.00", "0.0780", "500.00"),
                decision_utc=ts,
            )
            if last_dec["action"] == "ENTER":
                break
        assert last_dec is not None
        assert last_dec["action"] == "ENTER"
        assert last_dec["side"] == "yes"

        # 3. Suppose ask jumps to $0.9260 for 6s so first limit order expires unfilled (0 contracts filled)
        ts_exp = "2026-12-05T01:09:30Z"
        d_after_exp = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_book(ticker, ts_exp, "0.9230", "500.00", "0.0740", "500.00"),
            decision_utc=ts_exp,
        )
        # Episode was cancelled_unfilled, so coordinator is NOT stuck in pending_order_reconciliation!
        assert d_after_exp["skip_reason"] != "pending_order_reconciliation"
    finally:
        store.close()


def test_walk_forward_study_chronological_splits_and_autocalibration(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    raw = RawEventWriter(tmp_path / "raw", "wf-sess")
    cache_dir = tmp_path / "parquet"
    try:
        start0 = datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc)
        rows = []
        for m_idx in range(15):
            open_dt = start0 + timedelta(minutes=15 * m_idx)
            close_dt = open_dt + timedelta(minutes=15)
            settle_dt = close_dt + timedelta(seconds=5)
            ticker = f"KXBTC15M-WF-{m_idx:03d}"
            rows.append(
                {
                    "ticker": ticker,
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "settlement_ts": settle_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "status": "finalized",
                    "result": "yes",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                }
            )
            store.insert_book_observation(
                {
                    "session_id": "wf-sess",
                    "ticker": ticker,
                    "source_mode": "rest_snapshot",
                    "received_at_utc": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "assembled_at_utc": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "usable": True,
                    "crossed_book": False,
                    "degraded_gap_detected": False,
                    "exchange_ts_available": False,
                }
            )
            # Early $0.52 YES quote (lower drag than $0.49 NO) stops out at $0.41, followed by calm late sub-penny rally to $0.9600
            snaps = [
                (open_dt + timedelta(seconds=10), "0.5100", "500.00", "0.4800", "500.00"),
                (open_dt + timedelta(seconds=12), "0.5100", "500.00", "0.4800", "500.00"),
                (open_dt + timedelta(seconds=20), "0.4100", "500.00", "0.5800", "500.00"),
                (open_dt + timedelta(seconds=22), "0.4100", "500.00", "0.5800", "500.00"),
            ]
            # 14 calm late snapshots at 9m..10m elapsed ($0.9190 bid / $0.9220 ask), then +3% target at $0.9600
            for j in range(14):
                snaps.append((open_dt + timedelta(seconds=540 + j * 4), "0.9190", "500.00", "0.0780", "500.00"))
            snaps.append((open_dt + timedelta(seconds=610), "0.9600", "500.00", "0.0380", "500.00"))
            snaps.append((open_dt + timedelta(seconds=612), "0.9600", "500.00", "0.0380", "500.00"))

            for ts_dt, yb, ys, nb, ns in snaps:
                ts_s = ts_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                raw.append(
                    stream="orderbook_rest",
                    ticker=ticker,
                    received_at_utc=ts_s,
                    payload={"data": {"orderbook_fp": {"yes_dollars": [[yb, ys]], "no_dollars": [[nb, ns]]}}},
                )
        store.upsert_markets(rows)

        wf = run_walk_forward_study(store=store, raw_dir=tmp_path / "raw", cache_dir=cache_dir, min_trades_for_gate=5)
        assert wf["total_settled_l2_markets"] == 15
        assert wf["splits"]["train"]["count"] == 9
        assert wf["splits"]["val"]["count"] == 3
        assert wf["splits"]["holdout"]["count"] == 3
        assert wf["splits"]["train"]["last_close_utc"] <= wf["splits"]["val"]["first_open_utc"]
        assert wf["splits"]["val"]["last_close_utc"] <= wf["splits"]["holdout"]["first_open_utc"]

        sel_oos = wf["policies"][EXP_SUBPENNY_CALM_THETA]["oos_combined"]["250ms"]
        base_oos = wf["policies"]["exp_001_fixed_single_entry_3pct_baseline"]["oos_combined"]["250ms"]
        assert float(sel_oos["total_net_pnl_usd"]) > 0.0
        assert float(base_oos["total_net_pnl_usd"]) < 0.0
        assert wf["shadow_activation_gate"]["passed"] is True

        cached = get_cached_or_run_walk_forward(store=store, raw_dir=tmp_path / "raw", cache_dir=cache_dir)
        assert cached["generated_at_utc"] == wf["generated_at_utc"]

        coord = StrategyCoordinator(store=store)
        cal_status = coord.refresh_walk_forward_calibration(
            raw_dir=tmp_path / "raw",
            cache_dir=cache_dir,
            min_trades_for_gate=5,
        )
        assert cal_status["gate_passed"] is True
        assert coord.policy.experiment_id == EXP_SUBPENNY_CALM_THETA
        assert coord.path_model.unique_market_count >= 9

        # Verify safety gate blocks live shadow entries if min_trades_for_gate is not yet reached
        blocked = coord.refresh_walk_forward_calibration(
            raw_dir=tmp_path / "raw",
            cache_dir=cache_dir,
            min_trades_for_gate=100,
        )
        assert blocked["gate_passed"] is False
        assert coord.policy.safety_gate_blocked is True
        d_blocked = coord.evaluate_live_tick(
            market_meta=rows[-1],
            book=_book(rows[-1]["ticker"], rows[-1]["open_time"], "0.9190", "500.00", "0.0780", "500.00"),
            decision_utc=rows[-1]["open_time"],
        )
        assert d_blocked["action"] == "WAIT"
        assert "holding_cash_safety_gate" in d_blocked["skip_reason"]
    finally:
        store.close()


def test_coordinator_restart_never_collides_ids_and_preserves_window_entry_limit(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        records = [
            {
                "ticker": f"KXBTC15M-HIST-{i:03d}",
                "close_time_utc": f"2026-12-01T{(i % 20):02d}:15:00Z",
                "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
                "exit_reason": "target_3pct",
                "net_return": 0.033,
            }
            for i in range(30)
        ]
        mkt1 = {
            "ticker": "KXBTC15M-26DEC050200-00",
            "open_time": "2026-12-05T02:00:00Z",
            "close_time": "2026-12-05T02:15:00Z",
        }
        mkt2 = {
            "ticker": "KXBTC15M-26DEC050215-15",
            "open_time": "2026-12-05T02:15:00Z",
            "close_time": "2026-12-05T02:30:00Z",
        }

        coord1 = StrategyCoordinator(store=store, policy=CALM_THETA_SELECTIVE_POLICY, path_model=MatchedPathTableModel(records))
        base1 = datetime(2026, 12, 5, 2, 9, 0, tzinfo=timezone.utc)
        for i in range(13):
            ts = (base1 + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            coord1.evaluate_live_tick(
                market_meta=mkt1,
                book=_book(mkt1["ticker"], ts, "0.9190", "500.00", "0.0780", "500.00"),
                decision_utc=ts,
            )

        # Simulate container restart on same SQLite store
        coord2 = StrategyCoordinator(store=store, policy=CALM_THETA_SELECTIVE_POLICY, path_model=MatchedPathTableModel(records))
        # Must remember mkt1 already had an entry attempt and NOT re-enter mkt1
        base1_after = datetime(2026, 12, 5, 2, 10, 0, tzinfo=timezone.utc)
        d_same_mkt = None
        for i in range(13):
            ts = (base1_after + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            d_same_mkt = coord2.evaluate_live_tick(
                market_meta=mkt1,
                book=_book(mkt1["ticker"], ts, "0.9190", "500.00", "0.0780", "500.00"),
                decision_utc=ts,
            )
        assert d_same_mkt is not None
        assert d_same_mkt["action"] == "WAIT"
        assert d_same_mkt["skip_reason"] == "single_entry_per_window_baseline_limit"

        # Entering mkt2 must NOT overwrite coord1's order row in SQLite paper_orders
        base2 = datetime(2026, 12, 5, 2, 24, 0, tzinfo=timezone.utc)
        for i in range(13):
            ts = (base2 + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            coord2.evaluate_live_tick(
                market_meta=mkt2,
                book=_book(mkt2["ticker"], ts, "0.9190", "500.00", "0.0780", "500.00"),
                decision_utc=ts,
            )

        with store._lock:
            order_count = store._conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0]
        assert order_count == 2
    finally:
        store.close()


def test_audit_h1_h2_h4_no_live_deadlock_timestamp_parse_and_float_dip_parity(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        # 25 wins (+0.032) and 3 losses (-0.205) -> 89.3% hit rate (+0.0066 empirical EV, positive OOS),
        # plus 1 future fractional-second record "2026-12-05T03:00:00.500000Z" that MUST be excluded when open_time="2026-12-05T03:00:00Z"!
        records = []
        for i in range(28):
            is_win = i < 25
            records.append(
                {
                    "ticker": f"KXBTC15M-HIST-{i:03d}",
                    "close_time_utc": f"2026-12-02T{(i % 20):02d}:15:00Z",
                    "settlement_ts_utc": f"2026-12-02T{(i % 20):02d}:15:05Z",
                    "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
                    "exit_reason": "target_3pct" if is_win else "loss_stop",
                    "net_return": 0.032 if is_win else -0.205,
                }
            )
        records.append(
            {
                "ticker": "KXBTC15M-FUTURE-LEAK",
                "close_time_utc": "2026-12-05T03:00:00.500000Z",
                "settlement_ts_utc": "2026-12-05T03:00:05Z",
                "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
                "exit_reason": "loss_stop",
                "net_return": -0.99,
            }
        )
        model = MatchedPathTableModel(records)
        mkt = {
            "ticker": "KXBTC15M-26DEC050315-15",
            "open_time": "2026-12-05T03:00:00Z",
            "close_time": "2026-12-05T03:15:00Z",
        }
        coord = StrategyCoordinator(store=store, policy=CALM_THETA_SELECTIVE_POLICY, path_model=model)

        # Feed 6 ticks at mid=0.9300 (0.9290 bid / 0.9310 ask) then 7 ticks at mid=0.9200 (0.9190 bid / 0.9210 ask):
        # exact 0.010 dip where IEEE-754 0.93 - 0.92 == 0.010000000000000009!
        base = datetime(2026, 12, 5, 3, 9, 0, tzinfo=timezone.utc)
        last_dec = None
        for i in range(13):
            ts = (base + timedelta(seconds=i * 4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            bk = (
                _book(mkt["ticker"], ts, "0.9290", "500.00", "0.0690", "500.00")
                if i < 6
                else _book(mkt["ticker"], ts, "0.9190", "500.00", "0.0790", "500.00")
            )
            # Keep d30 >= 0 on final tick by having ticks 0..4 at 0.9300 (outside 30s window at i=12: 48s) and ticks 5..12 at 0.9200!
            if i == 5:
                bk = _book(mkt["ticker"], ts, "0.9190", "500.00", "0.0790", "500.00")
            last_dec = coord.evaluate_live_tick(market_meta=mkt, book=bk, decision_utc=ts)
            if last_dec["action"] == "ENTER":
                break

        assert last_dec is not None
        assert last_dec["action"] == "ENTER"
        # Future fractional-second record was strictly excluded (28 prior markets, not 29!)
        est = model.predict(
            features={"seconds_to_close": 300, "yes_ask": "0.9210", "spread_yes": "0.0020", "quote_mid_vol_60s": 0.003, "decision_utc": "2026-12-05T03:09:48Z"},
            side="yes",
            target_open_time_utc="2026-12-05T03:00:00Z",
        )
        assert est.n_unique_markets == 28
    finally:
        store.close()

