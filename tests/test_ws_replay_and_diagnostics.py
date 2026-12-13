"""TDD tests for receipt-ordered WebSocket + 1s BRTI replay, favorite-side diagnostics, and UI accounting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from typing import Any, Callable, Iterator
from unittest.mock import patch

import pytest

from kalshi_btc_lab.cli import main as cli_main
from kalshi_btc_lab.coordinator import (
    FAIR_VALUE_SETTLEMENT_POLICY,
    StrategyCoordinator,
)
from kalshi_btc_lab.fair_value import (
    BrtiRingBuffer,
    evaluate_qualification_gate,
)
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.storage import OperationalStore, _safe_segment
from kalshi_btc_lab.time_utils import parse_utc


def _make_brti_ring(close_dt: datetime, *, spot: float, start_offset_s: int = -180, end_offset_s: int = -25) -> BrtiRingBuffer:
    ring = BrtiRingBuffer(max_seconds=2400)
    vals: list[float] = []
    for sec in range(start_offset_s, end_offset_s + 1):
        ts_dt = close_dt + timedelta(seconds=sec)
        ts_ms = int(round(ts_dt.timestamp() * 1000))
        v = spot + (0.15 if sec % 2 == 0 else -0.15)
        avg60 = (sum(vals[-60:]) / 60.0) if len(vals) >= 60 else v
        w_sz = 60 if len(vals) >= 60 else len(vals)
        vals.append(v)
        ring.append(
            source_ts_ms=ts_ms,
            received_at_utc=(ts_dt + timedelta(milliseconds=80)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            value=f"{v:.2f}",
            avg_60s_value=f"{avg60:.4f}",
            avg_60s_window_size=w_sz,
        )
    return ring


def _raw_ws_line(
    *,
    session_id: str,
    received_at_utc: str,
    monotonic_ns: int,
    ws_message: dict,
) -> str:
    return (
        json.dumps(
            {
                "schema_version": 1,
                "session_id": session_id,
                "received_at_utc": received_at_utc,
                "monotonic_ns": monotonic_ns,
                "ws_message": ws_message,
            },
            separators=(",", ":"),
        )
        + "\n"
    )


def _brti_ws_envelope(*, ts_dt: datetime, value: float, avg60: float, window_size: int = 60, seq: int = 1) -> dict:
    ts_ms = int(round(ts_dt.timestamp() * 1000))
    recv_ms = ts_ms + 50
    return {
        "type": "cfbenchmarks_value",
        "sid": 1,
        "seq": seq,
        "sending_ts_ms": recv_ms,
        "msg": {
            "index_id": "BRTI",
            "received_at": recv_ms,
            "data": json.dumps({"time": ts_ms, "value": round(value, 2)}),
            "avg_60s_data": {"value": f"{avg60:.4f}", "window_size": window_size},
            "last_60s_windowed_average_15min": {"value": f"{avg60:.4f}", "window_size": window_size},
        },
    }


def test_frozen_exp004_cohort_spec_hash_preserved(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")
        assert coord.cohort_spec_hash() == "9530331fc2b1e863"
        assert FAIR_VALUE_SETTLEMENT_POLICY.max_spread_dollars == Decimal("0.0060")
        assert FAIR_VALUE_SETTLEMENT_POLICY.min_required_flip_move_usd == 50.0
        assert FAIR_VALUE_SETTLEMENT_POLICY.min_locked_settlement_ticks == 15
        assert FAIR_VALUE_SETTLEMENT_POLICY.max_locked_settlement_ticks == 57
        assert coord.status_dict()["qualification_gate"]["auto_promote_live"] is False
    finally:
        store.close()


def test_coordinator_reports_projected_favorite_rejection_reason_not_losing_yes_side(tmp_path: Path) -> None:
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")

        close_dt = datetime(2026, 12, 12, 19, 15, 0, tzinfo=timezone.utc)
        open_dt = close_dt - timedelta(minutes=15)
        dec_dt = close_dt - timedelta(seconds=24, milliseconds=800)
        dec_utc = dec_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # Spot ($46,600) is $200 below strike ($46,800) with 36 locked ticks -> NO is >99% favorite.
        ring = _make_brti_ring(close_dt, spot=46600.0, start_offset_s=-180, end_offset_s=-25)
        mkt = {
            "ticker": "KXBTC15M-26DEC121115-15",
            "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "strike_type": "greater_or_equal",
            "floor_strike": 46800.0,
        }

        # Case 1: Only NO bids ($0.998) exist; YES has zero bids -> NO ask is None, YES ask is $0.0020.
        bk_no_seller = OrderBookState(ticker=mkt["ticker"])
        bk_no_seller.apply_ws_snapshot(
            {
                "market_ticker": mkt["ticker"],
                "yes_dollars_fp": [],
                "no_dollars_fp": [["0.9980", "250"]],
                "ts_ms": int(round(dec_dt.timestamp() * 1000)) - 40,
            },
            seq=1,
            received_at_utc=dec_utc,
        )
        res1 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=bk_no_seller,
            decision_utc=dec_utc,
            brti_ring=ring,
            is_book_event=True,
        )
        assert res1["action"] == "WAIT"
        assert res1["skip_reason"] == "no_ask_liquidity"

        # Case 2: Favorite NO ask is $0.990 (> $0.9850 cap) while losing YES happens to pass structural gates ($0.56 ask, $0.555 bid -> wait: crossed if no_bid=0.99, so test wide uncrossed book: yes_bid=0.010, no_bid=0.440 -> YES ask=0.560, NO ask=0.990!).
        bk_above_cap = OrderBookState(ticker=mkt["ticker"])
        bk_above_cap.apply_ws_snapshot(
            {
                "market_ticker": mkt["ticker"],
                "yes_dollars_fp": [["0.0100", "200"]],
                "no_dollars_fp": [["0.4400", "200"]],
                "ts_ms": int(round(dec_dt.timestamp() * 1000)) - 20,
            },
            seq=2,
            received_at_utc=dec_utc,
        )
        res2 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=bk_above_cap,
            decision_utc=dec_utc,
            brti_ring=ring,
            is_book_event=True,
        )
        assert res2["action"] == "WAIT"
        assert str(res2["skip_reason"]).startswith("entry_worst_fill_above_cap")
        # Case 3 (Astra 6.3 mutation killer): YES bid $0.5580, NO bid $0.4400 -> losing YES ask is $0.5600 (spread $0.0020 <= $0.0060,
        # so losing YES passes ALL structural checks and reaches model evaluation with ~ -0.55 EV!), while favorite NO ask is $0.4420 < $0.5500!
        # Must report NO's rejection reason AND must NOT display losing YES's side or -0.55 EV!
        bk_underdog_passes_struct = OrderBookState(ticker=mkt["ticker"])
        bk_underdog_passes_struct.apply_ws_snapshot(
            {
                "market_ticker": mkt["ticker"],
                "yes_dollars_fp": [["0.5580", "200"]],
                "no_dollars_fp": [["0.4400", "200"]],
                "ts_ms": int(round(dec_dt.timestamp() * 1000)) - 10,
            },
            seq=3,
            received_at_utc=dec_utc,
        )
        res3 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=bk_underdog_passes_struct,
            decision_utc=dec_utc,
            brti_ring=ring,
            is_book_event=True,
        )
        assert res3["action"] == "WAIT"
        assert str(res3["skip_reason"]).startswith("entry_ask_outside_selective_band")
        assert res3["side"] is None
        assert res3["expected_net_return"] is None
    finally:
        store.close()


def test_qualification_gate_and_status_separate_attempts_fills_wins_losses_and_breakeven(tmp_path: Path) -> None:
    qg = evaluate_qualification_gate(
        [
            {
                "episode_id": "ep1",
                "opened_at_utc": "2026-12-11T19:00:00Z",
                "closed_at_utc": "2026-12-11T19:01:00Z",
                "completion_ordinal": 1,
                "filled_qty": 100,
                "committed_cash_usd": 94.0,
                "realized_net_proceeds_usd": 100.0,
                "net_pnl_usd": "6.0000",
            },
            {
                "episode_id": "ep2",
                "opened_at_utc": "2026-12-11T20:00:00Z",
                "closed_at_utc": "2026-12-11T20:01:00Z",
                "completion_ordinal": 2,
                "filled_qty": 100,
                "committed_cash_usd": 95.0,
                "realized_net_proceeds_usd": 95.0,
                "net_pnl_usd": "0.0000",
            },
            {
                "episode_id": "ep3",
                "opened_at_utc": "2026-12-12T19:00:00Z",
                "closed_at_utc": "2026-12-12T19:01:00Z",
                "completion_ordinal": 3,
                "filled_qty": 100,
                "committed_cash_usd": 90.0,
                "realized_net_proceeds_usd": 0.0,
                "net_pnl_usd": "-90.0000",
            },
        ]
    )
    assert qg["episodes"] == 3
    assert qg["wins"] == 1
    assert qg["losses"] == 1
    assert qg["flat"] == 1
    assert qg["avg_win_usd"] == 6.0
    assert qg["avg_loss_usd"] == 90.0
    assert qg["max_drawdown_usd"] == 90.0
    assert qg["max_single_day_share"] == round(2 / 3, 4)

    store = OperationalStore(tmp_path / "lab_acct.sqlite3")
    try:
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")
        # Submit an IOC buy intent that expires unfilled after market close
        coord.broker.submit_order_intent(
            intent_id="test_unfilled_1",
            episode_id="exp_004:KXBTC15M-26DEC121200-00:inst:1",
            ticker="KXBTC15M-26DEC121200-00",
            side="yes",
            side_action="buy",
            quantity="100",
            submitted_at_utc="2026-12-12T19:59:30Z",
            limit_price="0.9200",
            max_net_cost_per_contract="0.9300",
            reason="coordinator_brti_fair_value_settlement_entry",
            time_in_force="ioc",
            market_close_utc="2026-12-12T20:00:00Z",
            spec_hash=coord.cohort_spec_hash(),
        )
        coord.expire_stale_orders("2026-12-12T20:00:05Z")
        acct = coord.status_dict()["paper_account"]
        assert acct["entry_attempts_count"] == 1
        assert acct["filled_entries_count"] == 0
        assert acct["unfilled_attempts_count"] == 1
        assert acct["closed_episodes_count"] == 0
    finally:
        store.close()


def test_dashboard_js_tile4_single_day_trade_share_breakeven_and_skip_reasons() -> None:
    js_path = Path(__file__).resolve().parents[1] / "src" / "kalshi_btc_lab" / "static" / "dashboard.js"
    js_src = js_path.read_text(encoding="utf-8")

    assert "Single-Day Profit Cap" not in js_src
    assert "Single-Day Trade Share" in js_src
    assert "max_single_day_share" in js_src
    assert "$0.85" not in js_src

    node_bin = shutil.which("node")
    if node_bin:
        probe = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const fnBody = src.split('async function refresh()')[0];
const run = new Function(fnBody + '; return { explainBotState };')();
const pol = { min_entry_ask: '0.5500', max_entry_ask: '0.9850', safety_gate_blocked: false };
const qg = { harm_stop_triggered: false };
const cases = [
  ['stale_orderbook_age (2.10s>1.5s)', 'WebSocket'],
  ['rest_fallback_book_ineligible_for_ws_only_policy', 'WebSocket'],
  ['locked_ticks_outside_band (5 not in [15,57])', 'locked'],
  ['projected_gap_below_min ($2.10)', 'strike'],
  ['required_flip_move_below_min ($31.00)', '$50'],
  ['no_ask_liquidity', 'seller'],
  ['entry_worst_fill_above_cap (0.9940>0.9850)', '$0.9850'],
  ['entry_ask_outside_selective_band (0.4200<0.5500)', '$0.5500'],
  ['insufficient_brti_fair_value_edge (p_lo=0.95-c=0.96=-0.01<0.004)', 'discount'],
  ['scheduled_macro_release_blackout', 'economic'],
  ['brti_jump_shock_circuit_breaker', 'jumped'],
];
for (const [reason, needle] of cases) {
  const out = run.explainBotState({ action: 'WAIT', skip_reason: reason }, pol, qg, 30, { open_episodes_count: 0, pending_entries_count: 0 });
  if (!out.headline.toLowerCase().includes(needle.toLowerCase()) || out.headline.startsWith('Passing right now (')) {
    throw new Error(`Unmapped or wrong headline for ${reason}: ${out.headline}`);
  }
}
const pendEnter = run.explainBotState({ action: 'ENTER', side: 'yes' }, pol, qg, 25, { open_episodes_count: 0, pending_entries_count: 1 });
if (pendEnter.pill[0].toLowerCase().includes('entered') || !pendEnter.headline.toLowerCase().includes('waiting')) {
  throw new Error(`Pending ENTER claimed filled position prematurely: ${JSON.stringify(pendEnter)}`);
}
const pendHold = run.explainBotState({ action: 'HOLD', side: 'yes', skip_reason: 'pending_order_reconciliation' }, pol, qg, 25, { open_episodes_count: 0, pending_entries_count: 1 });
if (pendHold.headline.toLowerCase().includes('holding open')) {
  throw new Error(`Pending HOLD claimed open position prematurely: ${JSON.stringify(pendHold)}`);
}
const filledHold = run.explainBotState({ action: 'HOLD', side: 'yes', skip_reason: 'holding_for_settlement_or_overpriced_bid' }, pol, qg, 25, { open_episodes_count: 1, pending_entries_count: 0 });
if (!filledHold.headline.toLowerCase().includes('holding open')) {
  throw new Error(`Filled HOLD did not report open position: ${JSON.stringify(filledHold)}`);
}
"""
        proc = subprocess.run([node_bin, "-e", probe, str(js_path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout


def test_ws_replay_merges_receipt_order_ticks_and_separates_tick_grid_spread_arm(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import run_ws_brti_replay_study

    db_path = tmp_path / "lab.sqlite3"
    raw_dir = tmp_path / "raw"
    store = OperationalStore(db_path)
    try:
        close_dt = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)
        open_dt = close_dt - timedelta(minutes=15)
        ticker = "KXBTC15M-26DEC121000-00"
        store.upsert_markets(
            [
                {
                    "ticker": ticker,
                    "status": "finalized",
                    "result": "no",
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "47000.00",
                    "expiration_value_text": "46850.00",
                    "fee_multiplier": "1",
                }
            ]
        )

        # Write 180 seconds of 1s BRTI ticks at $46,850.00 ($150 below strike -> NO wins cleanly; final 60s avg = 46850.00).
        # Split across .jsonl.gz and .jsonl to exercise sealed + live raw log merging.
        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        gz_lines: list[str] = []
        plain_lines: list[str] = []
        vals: list[float] = []
        mono = 1_000_000_000
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            val = 46850.00
            vals.append(val)
            avg60 = sum(vals[-60:]) / min(60, len(vals))
            w_sz = min(60, len(vals))
            recv_utc = (ts_dt + timedelta(milliseconds=60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            mono += 1_000_000
            line = _raw_ws_line(
                session_id="sess-1",
                received_at_utc=recv_utc,
                monotonic_ns=mono,
                ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=val, avg60=avg60, window_size=w_sz, seq=idx + 1),
            )
            if sec < -60:
                gz_lines.append(line)
            else:
                plain_lines.append(line)
        with gzip.open(brti_dir / "brti_ws.jsonl.gz", "wt", encoding="utf-8") as fh:
            fh.writelines(gz_lines)
        (brti_dir / "brti_ws.jsonl").write_text("".join(plain_lines), encoding="utf-8")

        # Write WS L2 orderbook stream for market:
        # At T-35s (25 locked ticks): YES bid = $0.1400 (200), NO bid = $0.8500 (200) ->
        # NO best bid = $0.8500, NO best ask = 1 - 0.1400 = $0.8600 -> spread = $0.0100 (1 tick on 10c-90c grid!).
        # Followed 300ms later by a delta so PaperBroker (250ms latency) fills the IOC buy on arrival!
        ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(ticker)}"
        ob_dir.mkdir(parents=True, exist_ok=True)
        snap_dt = close_dt - timedelta(seconds=35)
        delta_dt = snap_dt + timedelta(milliseconds=300)
        ob_lines = [
            _raw_ws_line(
                session_id="sess-1",
                received_at_utc=snap_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=2_000_000_000,
                ws_message={
                    "type": "orderbook_snapshot",
                    "sid": 2,
                    "seq": 1,
                    "sending_ts_ms": int(round(snap_dt.timestamp() * 1000)) - 10,
                    "msg": {
                        "market_ticker": ticker,
                        "yes_dollars_fp": [["0.1400", "250"]],
                        "no_dollars_fp": [["0.8500", "250"]],
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-1",
                received_at_utc=delta_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=2_300_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 2,
                    "seq": 2,
                    "sending_ts_ms": int(round(delta_dt.timestamp() * 1000)) - 10,
                    "msg": {
                        "market_ticker": ticker,
                        "side": "yes",
                        "price_dollars": "0.1400",
                        "delta_fp": "-20",
                    },
                },
            ),
        ]
        (ob_dir / "orderbook_ws.jsonl").write_text("".join(ob_lines), encoding="utf-8")

        report = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            execution_latency_ms=250,
        )
        assert report["dataset_summary"]["distinct_settled_markets"] == 1
        assert report["dataset_summary"]["markets_with_complete_60s_brti"] == 1
        assert report["dataset_summary"]["settlement_reconstruction_exact_matches"] == 1

        ctrl = report["arms"]["control_exp004"]
        assert ctrl["orders_submitted"] == 0
        assert ctrl["completed_episodes"] == 0
        assert ctrl["favorite_rejection_reasons"]["spread_exceeds_max"]["distinct_markets"] == 1

        grid_fix = report["arms"]["spread_grid_fix_only"]
        assert grid_fix["orders_submitted"] == 1
        assert grid_fix["orders_filled"] == 1
        assert grid_fix["completed_episodes"] == 1
        assert grid_fix["wins"] == 1
        assert grid_fix["losses"] == 0
        assert grid_fix["total_net_pnl_usd"] > 12.0
        assert 250.0 <= grid_fix["mean_fill_delay_ms"] <= 350.0
        # Exact Decimal fee & P&L assertions at $0.8600 ask winning NO settlement:
        # 100c: gross $86.00 + fee ceil_0.0001(0.07 * 100 * 0.86 * 0.14 = 0.8428) = $86.8428 -> net +$13.1572
        # 50c:  gross $43.00 + fee ceil_0.0001(0.07 * 50 * 0.86 * 0.14 = 0.4214)  = $43.4214 -> net +$6.5786
        # 25c:  gross $21.50 + fee ceil_0.0001(0.07 * 25 * 0.86 * 0.14 = 0.2107)  = $21.7107 -> net +$3.2893
        assert grid_fix["total_net_pnl_usd"] == 13.1572
        assert grid_fix["total_fees_usd"] == 0.8428
        assert grid_fix["downside_sizing_comparison"]["100"]["total_net_pnl_usd"] == 13.1572
        assert grid_fix["downside_sizing_comparison"]["100"]["total_fees_usd"] == 0.8428
        assert grid_fix["downside_sizing_comparison"]["50"]["total_net_pnl_usd"] == 6.5786
        assert grid_fix["downside_sizing_comparison"]["50"]["total_fees_usd"] == 0.4214
        assert grid_fix["downside_sizing_comparison"]["25"]["total_net_pnl_usd"] == 3.2893
        assert grid_fix["downside_sizing_comparison"]["25"]["total_fees_usd"] == 0.2107
    finally:
        store.close()


def test_ws_replay_detects_sequence_gaps_and_reconnect_sid_changes_fail_closed(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import run_ws_brti_replay_study

    db_path = tmp_path / "lab_gap.sqlite3"
    raw_dir = tmp_path / "raw"
    store = OperationalStore(db_path)
    try:
        close_dt = datetime(2026, 12, 12, 18, 30, 0, tzinfo=timezone.utc)
        open_dt = close_dt - timedelta(minutes=15)
        ticker = "KXBTC15M-26DEC121030-30"
        store.upsert_markets(
            [
                {
                    "ticker": ticker,
                    "status": "finalized",
                    "result": "yes",
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "46200.00",
                    "fee_multiplier": "1",
                }
            ]
        )

        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        vals: list[float] = []
        b_lines: list[str] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            vals.append(46200.0)
            avg60 = sum(vals[-60:]) / min(60, len(vals))
            b_lines.append(
                _raw_ws_line(
                    session_id="sess-gap",
                    received_at_utc=(ts_dt + timedelta(milliseconds=40)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=1_000_000 * (idx + 1),
                    ws_message=_brti_ws_envelope(
                        ts_dt=ts_dt,
                        value=46200.0,
                        avg60=avg60,
                        window_size=min(60, len(vals)),
                        seq=idx + 1,
                    ),
                )
            )
        (brti_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        # Snapshot at T-70s (seq=1), then GAP delta at T-35s (seq=5 skipping 2..4!) offering a juicy $0.9200 YES ask.
        # Because seq jumped 1 -> 5, book MUST degrade fail-closed and NEVER enter on the gapped state!
        ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(ticker)}"
        ob_dir.mkdir(parents=True, exist_ok=True)
        t70 = close_dt - timedelta(seconds=70)
        t35 = close_dt - timedelta(seconds=35)
        t34 = close_dt - timedelta(seconds=34, milliseconds=500)
        ob_lines = [
            _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=t70.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=500_000_000,
                ws_message={
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 1,
                    "sending_ts_ms": int(round(t70.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": ticker,
                        "yes_dollars_fp": [["0.9180", "300"]],
                        "no_dollars_fp": [["0.0800", "300"]],
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=t35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=600_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 5,
                    "sending_ts_ms": int(round(t35.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": ticker,
                        "side": "no",
                        "price_dollars": "0.0800",
                        "delta_fp": "10",
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=t34.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=610_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 2,
                    "seq": 1,
                    "sending_ts_ms": int(round(t34.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": ticker,
                        "side": "no",
                        "price_dollars": "0.0800",
                        "delta_fp": "5",
                    },
                },
            ),
        ]
        (ob_dir / "orderbook_ws.jsonl").write_text("".join(ob_lines), encoding="utf-8")

        report = run_ws_brti_replay_study(store=store, raw_dir=raw_dir)
        assert report["dataset_summary"]["sequence_gap_events"] >= 1
        assert report["dataset_summary"]["markets_with_sequence_gaps"] == 1
        assert report["arms"]["control_exp004"]["orders_submitted"] == 0

        # Separate healthy-book SID change + duplicate seq=1 delta after seq=1 snapshot + missing-seq SID change probe
        ticker2 = "KXBTC15M-26DEC121045-45"
        close2 = close_dt + timedelta(minutes=15)
        open2 = close2 - timedelta(minutes=15)
        store.upsert_markets(
            [
                {
                    "ticker": ticker2,
                    "status": "finalized",
                    "result": "yes",
                    "open_time": open2.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close2.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "46200.00",
                    "fee_multiplier": "1",
                }
            ]
        )
        b2_lines: list[str] = []
        for idx, sec in enumerate(range(0, 900)):
            ts_dt = close_dt + timedelta(seconds=sec)
            vals.append(46200.0)
            avg60 = sum(vals[-60:]) / min(60, len(vals))
            b2_lines.append(
                _raw_ws_line(
                    session_id="sess-gap",
                    received_at_utc=(ts_dt + timedelta(milliseconds=40)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=2_000_000_000 + 1_000_000 * (idx + 1),
                    ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=60, seq=300 + idx),
                )
            )
        with (brti_dir / "brti_ws.jsonl").open("a", encoding="utf-8") as fh:
            fh.writelines(b2_lines)

        ob2_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(ticker2)}"
        ob2_dir.mkdir(parents=True, exist_ok=True)
        u35 = close2 - timedelta(seconds=35)
        u34_9 = u35 + timedelta(milliseconds=100)
        u34_7 = u35 + timedelta(milliseconds=300)
        # Healthy snapshot at T-35s submits entry; at +100ms a changed-SID delta missing seq arrives, followed at +300ms
        # by an old-SID seq=2 delta: the changed-SID delta MUST invalidate the stream so old-SID seq=2 CANNOT fill!
        (ob2_dir / "orderbook_ws.jsonl").write_text(
            _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=u35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=3_000_000_000,
                ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(u35.timestamp() * 1000)), "msg": {"market_ticker": ticker2, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}},
            )
            + _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=u34_9.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=3_010_000_000,
                ws_message={"type": "orderbook_delta", "sid": 2, "sending_ts_ms": int(round(u34_9.timestamp() * 1000)), "msg": {"market_ticker": ticker2, "side": "no", "price_dollars": "0.0820", "delta_fp": "-250"}},
            )
            + _raw_ws_line(
                session_id="sess-gap",
                received_at_utc=u34_7.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=3_030_000_000,
                ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(u34_7.timestamp() * 1000)), "msg": {"market_ticker": ticker2, "side": "yes", "price_dollars": "0.9140", "delta_fp": "5"}},
            ),
            encoding="utf-8",
        )
        rep2 = run_ws_brti_replay_study(store=store, raw_dir=raw_dir, since_utc=close2.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert rep2["dataset_summary"]["distinct_settled_markets"] == 1
        assert rep2["dataset_summary"]["markets_with_sequence_gaps"] == 1
        assert rep2["arms"]["control_exp004"]["orders_filled"] == 0
    finally:
        store.close()


def test_ws_replay_vol_scaled_and_earlier_timing_arms_and_cli_subcommand(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "state" / "kalshi_lab.sqlite3"
    raw_dir = tmp_path / "raw"
    out_json = tmp_path / "ws_replay_out.json"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = OperationalStore(db_path)
    try:
        close_dt = datetime(2026, 12, 12, 19, 0, 0, tzinfo=timezone.utc)
        open_dt = close_dt - timedelta(minutes=15)
        ticker = "KXBTC15M-26DEC121100-00"
        store.upsert_markets(
            [
                {
                    "ticker": ticker,
                    "status": "finalized",
                    "result": "yes",
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "46007.00",
                    "fee_multiplier": "1",
                }
            ]
        )

        # Calm BTC ($46,007 vs $46,000 strike -> +$7 gap): at T-10.8s (49 locked ticks, 11 remaining),
        # required flip move stays ~$38-$42 < $50 throughout the 1.5s fresh-book window (control rejects),
        # while |z| > 3.3 sigma and p_lo > 0.95!
        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        vals: list[float] = []
        b_lines: list[str] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            vals.append(46007.0)
            avg60 = sum(vals[-60:]) / min(60, len(vals))
            b_lines.append(
                _raw_ws_line(
                    session_id="sess-vol",
                    received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=1_000_000 * (idx + 1),
                    ws_message=_brti_ws_envelope(
                        ts_dt=ts_dt,
                        value=46007.0,
                        avg60=avg60,
                        window_size=min(60, len(vals)),
                        seq=idx + 1,
                    ),
                )
            )
        (brti_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(ticker)}"
        ob_dir.mkdir(parents=True, exist_ok=True)
        t15 = close_dt - timedelta(seconds=10, milliseconds=800)
        t15_fill = t15 + timedelta(milliseconds=300)
        ob_lines = [
            _raw_ws_line(
                session_id="sess-vol",
                received_at_utc=t15.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=900_000_000,
                ws_message={
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 1,
                    "sending_ts_ms": int(round(t15.timestamp() * 1000)) - 5,
                    "msg": {
                        "market_ticker": ticker,
                        "yes_dollars_fp": [["0.9140", "250"]],
                        "no_dollars_fp": [["0.0820", "250"]],
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-vol",
                received_at_utc=t15_fill.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=910_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 2,
                    "sending_ts_ms": int(round(t15_fill.timestamp() * 1000)) - 5,
                    "msg": {
                        "market_ticker": ticker,
                        "side": "no",
                        "price_dollars": "0.0820",
                        "delta_fp": "-10",
                    },
                },
            ),
        ]
        (ob_dir / "orderbook_ws.jsonl").write_text("".join(ob_lines), encoding="utf-8")
    finally:
        store.close()

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    rc = cli_main(["ws-replay", "--latency-ms", "250", "--output", str(out_json)])
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["arms"]["control_exp004"]["orders_submitted"] == 0
    assert payload["arms"]["control_exp004"]["favorite_rejection_reasons"]["required_flip_move_below_min"]["distinct_markets"] == 1
    assert payload["arms"]["vol_scaled_2sigma_only"]["orders_filled"] == 1
    assert "timing_60_120s_only" in payload["arms"]
    assert "forecast_calibration_1s" in payload


def test_astra63_r1_cli_readonly_db_isolation_collision_and_arg_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    data_root = tmp_path / "data"
    state_dir = data_root / "state"
    raw_dir = data_root / "raw"
    state_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "kalshi_lab.sqlite3"
    store = OperationalStore(db_path)
    store.close()

    before_bytes = db_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    monkeypatch.setenv("DATA_DIR", str(data_root))

    # 1) --output colliding with db_path, state_dir, or raw_dir MUST fail without touching db_path!
    rc_collide = cli_main(["ws-replay", "--output", str(db_path)])
    assert rc_collide != 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

    rc_raw_collide = cli_main(["ws-replay", "--output", str(raw_dir / "out.json")])
    assert rc_raw_collide != 0

    # 2) Nonexistent data-dir MUST fail without creating a brand-new SQLite database!
    missing_root = tmp_path / "does_not_exist"
    rc_missing = cli_main(["ws-replay", "--data-dir", str(missing_root), "--output", str(tmp_path / "m.json")])
    assert rc_missing != 0
    assert not (missing_root / "state" / "kalshi_lab.sqlite3").exists()

    # 3) Invalid bounds / negative latency / negative eval interval / bad EXECUTION_MODE or SERIES_TICKER MUST fail!
    assert cli_main(["ws-replay", "--since-utc", "not-a-timestamp"]) != 0
    assert cli_main(["ws-replay", "--since-utc", "2026-12-12T10:00:00Z", "--until-utc", "2026-12-12T09:00:00Z"]) != 0
    assert cli_main(["ws-replay", "--latency-ms", "-5"]) != 0
    assert cli_main(["ws-replay", "--eval-interval-ms", "-1"]) != 0

    monkeypatch.setenv("SERIES_TICKER", "KXETH15M")
    assert cli_main(["ws-replay", "--output", str(tmp_path / "bad_series.json")]) != 0
    monkeypatch.setenv("SERIES_TICKER", "KXBTC15M")
    monkeypatch.setenv("EXECUTION_MODE", "live")
    assert cli_main(["ws-replay", "--output", str(tmp_path / "bad_mode.json")]) != 0
    monkeypatch.setenv("EXECUTION_MODE", "paper_readonly")

    # 4) Ordinary valid run leaves SQLite file 100% byte-identical!
    valid_out = tmp_path / "clean_report.json"
    assert cli_main(["ws-replay", "--output", str(valid_out)]) == 0
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha


def test_astra63_r1_t60_benchmark_early_exit_after_fill_harm_stop_and_series_filter(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import run_ws_brti_replay_study

    db_path = tmp_path / "lab.sqlite3"
    raw_dir = tmp_path / "raw"
    store = OperationalStore(db_path)
    try:
        # Include an invalid non-BTC series market (KXETH15M) + missing-fee BTC market + valid BTC market:
        # 1) KXETH15M must be ignored completely.
        # 2) Valid BTC market has T-60s quote (exercises benchmark total_fee_usd without KeyError!),
        #    enters YES at T-34.1s ($0.918 ask), then BRTI reverses sharply below strike while deep delta fills buy
        #    at T-33.8s without moving top quote, forcing immediate fair_value_overpriced_bid_exit on T-33.5s delta!
        close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
        open_dt = close_dt - timedelta(minutes=15)
        btc_tkr = "KXBTC15M-26DEC121200-00"
        eth_tkr = "KXETH15M-26DEC121200-00"
        nofee_tkr = "KXBTC15M-26DEC121215-15"
        store.upsert_markets(
            [
                {
                    "ticker": btc_tkr,
                    "status": "finalized",
                    "result": "no",
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "45900.00",
                    "fee_multiplier": "1",
                },
                {
                    "ticker": eth_tkr,
                    "status": "finalized",
                    "result": "yes",
                    "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "46200.00",
                    "fee_multiplier": "1",
                },
                {
                    "ticker": nofee_tkr,
                    "status": "finalized",
                    "result": "yes",
                    "open_time": (open_dt + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": (close_dt + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "46200.00",
                    "fee_multiplier": "0",
                },
            ]
        )

        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        vals: list[float] = []
        b_lines: list[str] = []
        for idx, sec in enumerate(range(-180, 900)):
            ts_dt = close_dt + timedelta(seconds=sec)
            val = 46150.0 if sec <= -35 else 45400.0
            avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else val
            w_sz = min(60, len(vals))
            vals.append(val)
            # Final tick for btc_tkr (sec == -1) arrives 250ms AFTER close_dt to test post-close T+5s settlement audit!
            recv_dt = (close_dt + timedelta(milliseconds=250)) if sec == -1 else (ts_dt + timedelta(milliseconds=30))
            b_lines.append(
                _raw_ws_line(
                    session_id="sess-b5",
                    received_at_utc=recv_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=1_000_000 * (idx + 1),
                    ws_message=_brti_ws_envelope(
                        ts_dt=ts_dt,
                        value=val,
                        avg60=avg60,
                        window_size=w_sz,
                        seq=idx + 1,
                    ),
                )
            )
        (brti_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        # Write matching logs for eth_tkr and nofee_tkr (must NOT fill!)
        for skip_tkr, base_close in ((eth_tkr, close_dt), (nofee_tkr, close_dt + timedelta(minutes=15))):
            s_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(skip_tkr)}"
            s_dir.mkdir(parents=True, exist_ok=True)
            t_s = base_close - timedelta(seconds=30)
            (s_dir / "orderbook_ws.jsonl").write_text(
                _raw_ws_line(
                    session_id="sess-b5",
                    received_at_utc=t_s.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=500_000_000,
                    ws_message={
                        "type": "orderbook_snapshot",
                        "sid": 9,
                        "seq": 1,
                        "sending_ts_ms": int(round(t_s.timestamp() * 1000)),
                        "msg": {
                            "market_ticker": skip_tkr,
                            "yes_dollars_fp": [["0.9140", "250"]],
                            "no_dollars_fp": [["0.0820", "250"]],
                        },
                    },
                )
                + _raw_ws_line(
                    session_id="sess-b5",
                    received_at_utc=(t_s + timedelta(milliseconds=300)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=510_000_000,
                    ws_message={
                        "type": "orderbook_delta",
                        "sid": 9,
                        "seq": 2,
                        "sending_ts_ms": int(round((t_s + timedelta(milliseconds=300)).timestamp() * 1000)),
                        "msg": {
                            "market_ticker": skip_tkr,
                            "side": "no",
                            "price_dollars": "0.0820",
                            "delta_fp": "-5",
                        },
                    },
                ),
                encoding="utf-8",
            )

        # For btc_tkr:
        # - Put later deltas in .jsonl.gz and EARLIER T-60s snapshot in .jsonl to test Blocker #7 file-order merge!
        ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(btc_tkr)}"
        ob_dir.mkdir(parents=True, exist_ok=True)
        t60 = close_dt - timedelta(seconds=60)
        t34_1 = close_dt - timedelta(seconds=34, milliseconds=100)
        t33_8 = close_dt - timedelta(seconds=33, milliseconds=800)  # +300ms after entry, AFTER T-34s BRTI drop; deep delta only!
        t33_5 = close_dt - timedelta(seconds=33, milliseconds=500)  # +300ms after exit submitted; deep delta fills exit!

        plain_early = _raw_ws_line(
            session_id="sess-b5",
            received_at_utc=t60.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            monotonic_ns=100_000_000,
            ws_message={
                "type": "orderbook_snapshot",
                "sid": 1,
                "seq": 1,
                "sending_ts_ms": int(round(t60.timestamp() * 1000)),
                "msg": {
                    "market_ticker": btc_tkr,
                    "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]],
                    "no_dollars_fp": [["0.0820", "250"], ["0.0500", "50"]],
                },
            },
        )
        gz_later = [
            _raw_ws_line(
                session_id="sess-b5",
                received_at_utc=t34_1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=200_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 2,
                    "sending_ts_ms": int(round(t34_1.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": btc_tkr,
                        "side": "yes",
                        "price_dollars": "0.9140",
                        "delta_fp": "10",
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-b5",
                received_at_utc=t33_8.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=210_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 3,
                    "sending_ts_ms": int(round(t33_8.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": btc_tkr,
                        "side": "yes",
                        "price_dollars": "0.5000",
                        "delta_fp": "5",
                    },
                },
            ),
            _raw_ws_line(
                session_id="sess-b5",
                received_at_utc=t33_5.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=220_000_000,
                ws_message={
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 4,
                    "sending_ts_ms": int(round(t33_5.timestamp() * 1000)),
                    "msg": {
                        "market_ticker": btc_tkr,
                        "side": "yes",
                        "price_dollars": "0.5000",
                        "delta_fp": "5",
                    },
                },
            ),
        ]
        (ob_dir / "orderbook_ws.jsonl").write_text(plain_early, encoding="utf-8")
        with gzip.open(ob_dir / "orderbook_ws.jsonl.gz", "wt", encoding="utf-8") as fh:
            fh.writelines(gz_later)

        rep = run_ws_brti_replay_study(store=store, raw_dir=raw_dir)
        # KXETH15M excluded -> only 2 KXBTC15M markets considered; 1 has Complete 60s BRTI via T+250ms post-close audit!
        assert rep["dataset_summary"]["distinct_settled_markets"] == 2
        assert rep["dataset_summary"]["markets_with_complete_60s_brti"] >= 1
        assert rep["benchmarks"]["buy_market_favorite_at_60s"]["eligible_markets"] == 1
        assert rep["benchmarks"]["buy_market_favorite_at_60s"]["total_fees_usd"] > 0.0

        ctrl = rep["arms"]["control_exp004"]
        assert ctrl["completed_episodes"] == 1
        assert ctrl["episodes_sample"][0]["exit_reason"] == "fair_value_overpriced_bid_exit"
        # Exiting YES early into $0.914 bid loses < $3 in spread+fees instead of -$92.33 at settlement!
        assert ctrl["total_net_pnl_usd"] > -5.0
        assert ctrl["favorite_rejection_reasons"]["fee_multiplier_not_loaded"]["distinct_markets"] == 1
    finally:
        store.close()


def test_astra63_r1_reconnect_snapshot_duplicate_seq_harm_stop_decimal_and_pending_ui(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import run_ws_brti_replay_study

    # 1) Exact Decimal rounding parity in evaluate_qualification_gate ($0.0010/$0.0011 vs $0.0009/$0.0012)
    ep_pair_a = [
        {"episode_id": "a1", "opened_at_utc": "2026-12-11T01:00:00Z", "closed_at_utc": "2026-12-11T01:01:00Z", "completion_ordinal": 1, "filled_qty": 100, "committed_cash_usd": "90.0000", "realized_net_proceeds_usd": "90.0010", "net_pnl_usd": "0.0010"},
        {"episode_id": "a2", "opened_at_utc": "2026-12-12T01:00:00Z", "closed_at_utc": "2026-12-12T01:01:00Z", "completion_ordinal": 2, "filled_qty": 100, "committed_cash_usd": "90.0000", "realized_net_proceeds_usd": "90.0011", "net_pnl_usd": "0.0011"},
    ]
    ep_pair_b = [
        {"episode_id": "b1", "opened_at_utc": "2026-12-11T01:00:00Z", "closed_at_utc": "2026-12-11T01:01:00Z", "completion_ordinal": 1, "filled_qty": 100, "committed_cash_usd": "90.0000", "realized_net_proceeds_usd": "90.0009", "net_pnl_usd": "0.0009"},
        {"episode_id": "b2", "opened_at_utc": "2026-12-12T01:00:00Z", "closed_at_utc": "2026-12-12T01:01:00Z", "completion_ordinal": 2, "filled_qty": 100, "committed_cash_usd": "90.0000", "realized_net_proceeds_usd": "90.0012", "net_pnl_usd": "0.0012"},
    ]
    assert evaluate_qualification_gate(ep_pair_a)["avg_win_usd"] == evaluate_qualification_gate(ep_pair_b)["avg_win_usd"] == 0.0011

    # 2) Pending IOC order before fill MUST show open_episodes_count == 0 (no filled contracts yet) and pending_entries_count == 1
    store_p = OperationalStore(tmp_path / "pending.sqlite3")
    try:
        coord = StrategyCoordinator(store=store_p, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")
        coord.broker.submit_order_intent(
            intent_id="pend_1",
            episode_id="exp_004:KXBTC15M-26DEC121300-00:inst:1",
            ticker="KXBTC15M-26DEC121300-00",
            side="yes",
            side_action="buy",
            quantity="100",
            submitted_at_utc="2026-12-12T20:59:30Z",
            limit_price="0.9200",
            max_net_cost_per_contract="0.9300",
            reason="coordinator_brti_fair_value_settlement_entry",
            time_in_force="ioc",
            market_close_utc="2026-12-12T21:00:00Z",
            spec_hash=coord.cohort_spec_hash(),
        )
        acct_p = coord.status_dict()["paper_account"]
        assert acct_p["entry_attempts_count"] == 1
        assert acct_p["filled_entries_count"] == 0
        assert acct_p["unfilled_attempts_count"] == 0
        assert acct_p["pending_entries_count"] == 1
        assert acct_p["open_episodes_count"] == 0
    finally:
        store_p.close()

    # 3) Reconnect snapshot reusing (session, sid=1, seq=1) wiping ask MUST prevent fill, AND 4 losing rounds MUST stop at 3rd loss!
    db_path = tmp_path / "harm.sqlite3"
    raw_dir = tmp_path / "raw_harm"
    store = OperationalStore(db_path)
    try:
        base_close = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone.utc)
        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        b_lines: list[str] = []
        vals: list[float] = []
        mono = 1_000_000
        # 5 markets 1 hour apart: market 0 tests reconnect snapshot wiping ask (0 fills); markets 1..4 are 4 eligible losing markets (must cap at 3 fills via harm stop!)
        mkts = []
        for m_idx in range(5):
            c_dt = base_close + timedelta(hours=m_idx)
            o_dt = c_dt - timedelta(minutes=15)
            tkr = f"KXBTC15M-26DEC120{m_idx}00-00"
            mkts.append((m_idx, tkr, o_dt, c_dt))
            store.upsert_markets(
                [
                    {
                        "ticker": tkr,
                        "status": "finalized",
                        "result": "no",  # YES entries lose at settlement!
                        "open_time": o_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "close_time": c_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "strike_type": "greater_or_equal",
                        "floor_strike_text": "46000.00",
                        "expiration_value_text": "45950.00",
                        "fee_multiplier": "1",
                    }
                ]
            )
            for sec in range(-180, 0):
                ts_dt = c_dt + timedelta(seconds=sec)
                vals.append(46200.0)
                avg60 = sum(vals[-60:]) / min(60, len(vals))
                mono += 1_000_000
                b_lines.append(
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=(ts_dt + timedelta(milliseconds=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=mono,
                        ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=min(60, len(vals)), seq=len(vals)),
                    )
                )

            ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
            ob_dir.mkdir(parents=True, exist_ok=True)
            t35 = c_dt - timedelta(seconds=35)
            t34_7 = t35 + timedelta(milliseconds=300)
            if m_idx == 0:
                # Reconnect snapshot reusing sid=1, seq=1 at T-34.85s removes NO bids (wipes YES ask!), followed by seq=2 delta on YES bid
                t_reconn = t35 + timedelta(milliseconds=150)
                lines_m = [
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=t35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=10_000_000,
                        ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t35.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}},
                    ),
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=t_reconn.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=11_000_000,
                        ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_reconn.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": []}},
                    ),
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=t34_7.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=12_000_000,
                        ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t34_7.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.9140", "delta_fp": "10"}},
                    ),
                ]
            else:
                lines_m = [
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=t35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=20_000_000 * m_idx,
                        ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t35.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}},
                    ),
                    _raw_ws_line(
                        session_id="sess-h",
                        received_at_utc=t34_7.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=20_000_000 * m_idx + 1_000_000,
                        ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t34_7.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-10"}},
                    ),
                ]
            (ob_dir / "orderbook_ws.jsonl").write_text("".join(lines_m), encoding="utf-8")
        (brti_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        rep = run_ws_brti_replay_study(store=store, raw_dir=raw_dir)
        ctrl = rep["arms"]["control_exp004"]
        # Market 0 unfilled (1 submitted, 0 filled) + Markets 1..3 filled (3 losses -> harm stop latches!) + Market 4 blocked by harm stop!
        assert ctrl["completed_episodes"] == 3
        assert ctrl["losses"] == 3
        assert ctrl["harm_stop_latched"] is True
        assert ctrl["favorite_rejection_reasons"]["holding_cash_safety_gate"]["distinct_markets"] == 1
    finally:
        store.close()


def test_astra63_r2_hardlink_uri_hash_no_sidecars_and_direct_api_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import os
    from kalshi_btc_lab.ws_replay import run_ws_brti_replay_study

    # 1) Directory containing '#' in path must open exact DB via escaped URI and create ZERO -wal / -shm / sibling files!
    hash_root = tmp_path / "data#2026"
    state_dir = hash_root / "state"
    raw_dir = hash_root / "raw"
    parquet_dir = hash_root / "parquet"
    state_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    parquet_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "kalshi_lab.sqlite3"

    close_dt = datetime(2026, 12, 12, 22, 0, 0, tzinfo=timezone.utc)
    open_dt = close_dt - timedelta(minutes=15)
    tkr = "KXBTC15M-26DEC121400-00"
    store = OperationalStore(db_path)
    store.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46100.00",
                "fee_multiplier": "1",
            }
        ]
    )
    store.close()
    # Remove any -wal/-shm left by OperationalStore after close so state_dir starts with ONLY kalshi_lab.sqlite3
    for sidecar in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if sidecar.exists():
            sidecar.unlink()

    ob_file = raw_dir / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    ob_file.parent.mkdir(parents=True, exist_ok=True)
    t30 = close_dt - timedelta(seconds=30)
    ob_file.write_text(
        _raw_ws_line(
            session_id="s-hl",
            received_at_utc=t30.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            monotonic_ns=1000,
            ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t30.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9100", "100"]], "no_dollars_fp": []}},
        ),
        encoding="utf-8",
    )
    raw_sha_before = hashlib.sha256(ob_file.read_bytes()).hexdigest()
    pq_dummy = parquet_dir / "part-0.parquet"
    pq_dummy.write_bytes(b"PAR1_DUMMY_14B")
    pq_sha_before = hashlib.sha256(pq_dummy.read_bytes()).hexdigest()
    db_sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    state_inventory_before = sorted(p.name for p in state_dir.iterdir())
    parent_inventory_before = sorted(p.name for p in tmp_path.iterdir())

    # 2) Hard links outside raw/ and parquet/ pointing to protected files MUST NOT corrupt protected files!
    hl_raw = tmp_path / "hardlink_to_raw.json"
    hl_pq = tmp_path / "hardlink_to_pq.json"
    os.link(ob_file, hl_raw)
    os.link(pq_dummy, hl_pq)
    assert cli_main(["ws-replay", "--data-dir", str(hash_root), "--output", str(hl_raw)]) != 0
    assert cli_main(["ws-replay", "--data-dir", str(hash_root), "--output", str(hl_pq)]) != 0
    assert hashlib.sha256(ob_file.read_bytes()).hexdigest() == raw_sha_before
    assert hashlib.sha256(pq_dummy.read_bytes()).hexdigest() == pq_sha_before

    # 3) Valid CLI run on data#2026 finds the 1 settled market, creates no sibling `data` file, and creates NO -wal/-shm sidecars!
    clean_out = tmp_path / "hash_dir_out.json"
    assert cli_main(["ws-replay", "--data-dir", str(hash_root), "--output", str(clean_out)]) == 0
    rep = json.loads(clean_out.read_text(encoding="utf-8"))
    assert rep["dataset_summary"]["distinct_settled_markets"] == 1
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before
    assert sorted(p.name for p in state_dir.iterdir()) == state_inventory_before
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "hash_dir_out.json") == sorted(
        [*parent_inventory_before, "hardlink_to_pq.json", "hardlink_to_raw.json"]
    )

    # 4) Direct Python API validation rejects float timing (-0.5) and bad EXECUTION_MODE / SERIES_TICKER!
    with pytest.raises(ValueError):
        run_ws_brti_replay_study(store=None, raw_dir=raw_dir, execution_latency_ms=-0.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_ws_brti_replay_study(store=None, raw_dir=raw_dir, eval_min_interval_ms=-0.5)  # type: ignore[arg-type]
    monkeypatch.setenv("EXECUTION_MODE", "live")
    with pytest.raises(ValueError):
        run_ws_brti_replay_study(store=None, raw_dir=raw_dir)
    monkeypatch.setenv("EXECUTION_MODE", "paper_readonly")
    monkeypatch.setenv("SERIES_TICKER", "KXETH15M")
    with pytest.raises(ValueError):
        run_ws_brti_replay_study(store=None, raw_dir=raw_dir)
    monkeypatch.setenv("SERIES_TICKER", "KXBTC15M")


def test_astra63_r2_slot_isolation_brti_quote_sig_malformed_frames_ties_and_fee_provenance(tmp_path: Path) -> None:
    from kalshi_btc_lab.collectors.ws_adapter import parse_cfbenchmarks_value_message
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, run_ws_brti_replay_study

    db_path = tmp_path / "r2.sqlite3"
    raw_dir = tmp_path / "raw_r2"
    store = OperationalStore(db_path)
    try:
        # Build 3 settled markets:
        # M1: Astra R2 Blocker #3 positive_spread cross-arm isolation + Blocker #4 BRTI quote-signature update
        # M2: Astra R2 Blocker #5 malformed frames (seq=2.9, sid=[], negative seq, missing delta_fp, non-dict BRTI, equal seq=1 delta, negative size gap count)
        # M3: Astra R2 Blocker #6 cross-session UTC tie preserving same-session monotonic order + Blocker #7 series_metadata fee invalidation!
        c1 = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)
        c2 = datetime(2026, 12, 12, 16, 0, 0, tzinfo=timezone.utc)
        c3 = datetime(2026, 12, 12, 17, 0, 0, tzinfo=timezone.utc)
        m1, m2, m3 = "KXBTC15M-26DEC120700-00", "KXBTC15M-26DEC120800-00", "KXBTC15M-26DEC120900-00"
        store.upsert_markets(
            [
                {"ticker": m1, "status": "finalized", "result": "yes", "open_time": (c1 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c1.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46007.80", "fee_multiplier": "1"},
                {"ticker": m2, "status": "finalized", "result": "yes", "open_time": (c2 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c2.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"},
                {"ticker": m3, "status": "finalized", "result": "no", "open_time": (c3 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c3.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "45800.00", "fee_multiplier": "1"},
            ]
        )

        brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
        brti_dir.mkdir(parents=True, exist_ok=True)
        b_lines: list[str] = []
        # Include a non-object BRTI msg body (Blocker #5) — must NOT raise AttributeError!
        b_lines.append(
            _raw_ws_line(
                session_id="s-r2",
                received_at_utc=(c1 - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=10,
                ws_message={"type": "cfbenchmarks_value", "sid": 1, "seq": 1, "msg": "corrupt_non_dict_body"},
            )
        )
        for base_c, spot_v in ((c1, 46007.80), (c2, 46200.0), (c3, 46200.0)):
            vals: list[float] = []
            for idx, sec in enumerate(range(-180, 0)):
                ts_dt = base_c + timedelta(seconds=sec)
                avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else spot_v
                w_sz = min(60, len(vals))
                vals.append(spot_v)
                recv_dt = (ts_dt + timedelta(milliseconds=30)) if not (base_c == c1 and sec == -10) else (base_c - timedelta(seconds=9, milliseconds=970))
                if base_c == c3 and sec <= -35:
                    # The two sessions joining at the tie must have an actual startup history.
                    store.insert_brti_observation(parse_cfbenchmarks_value_message(
                        _brti_ws_envelope(ts_dt=ts_dt, value=spot_v, avg60=avg60, window_size=w_sz, seq=idx + 2),
                        received_at_utc=recv_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    ))
                b_lines.append(
                    _raw_ws_line(
                        session_id="s-r2",
                        received_at_utc=recv_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=1_000_000 * (idx + 1),
                        ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=spot_v, avg60=avg60, window_size=w_sz, seq=idx + 2),
                    )
                )
        # Add M3 same-timestamp reversal BRTI tick in session B with monotonic_ns = 100 (after B snapshot mono=99!)
        t_tie = c3 - timedelta(seconds=34, milliseconds=500)
        b_lines.append(
            _raw_ws_line(
                session_id="sess-B",
                received_at_utc=t_tie.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=100,
                ws_message=_brti_ws_envelope(ts_dt=c3 - timedelta(seconds=34), value=45700.0, avg60=46200.0, window_size=60, seq=999),
            )
        )
        (brti_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        # M1: Astra's positive_spread reproduction where vol_scaled_2sigma_only fills at T-9.55s; control_exp004 MUST get $0.0000
        # BOTH when run alone AND when run alongside all 7 arms!
        ob1_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m1)}"
        ob1_dir.mkdir(parents=True, exist_ok=True)
        (ob1_dir / "orderbook_ws.jsonl").write_text(
            "".join(
                [
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c1 - timedelta(seconds=10, milliseconds=800)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=10, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((c1 - timedelta(seconds=10, milliseconds=800)).timestamp() * 1000)), "msg": {"market_ticker": m1, "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c1 - timedelta(seconds=10, milliseconds=700)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=20, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round((c1 - timedelta(seconds=10, milliseconds=700)).timestamp() * 1000)), "msg": {"market_ticker": m1, "side": "no", "price_dollars": "0.0820", "delta_fp": "-250"}}),
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c1 - timedelta(seconds=9, milliseconds=850)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=30, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round((c1 - timedelta(seconds=9, milliseconds=850)).timestamp() * 1000)), "msg": {"market_ticker": m1, "side": "no", "price_dollars": "0.0820", "delta_fp": "250"}}),
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c1 - timedelta(seconds=9, milliseconds=550)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=40, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 4, "sending_ts_ms": int(round((c1 - timedelta(seconds=9, milliseconds=550)).timestamp() * 1000)), "msg": {"market_ticker": m1, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}),
                ]
            ),
            encoding="utf-8",
        )

        # M2: Adversarial malformed frames (seq=2.9, equal seq=1 delta, negative resting qty, missing delta_fp, invalid side, list sid)
        ob2_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m2)}"
        ob2_dir.mkdir(parents=True, exist_ok=True)
        t2_35 = c2 - timedelta(seconds=35)
        (ob2_dir / "orderbook_ws.jsonl").write_text(
            "".join(
                [
                    # List SID snapshot -> rejected
                    _raw_ws_line(session_id="s-r2", received_at_utc=(t2_35 - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": [1], "seq": 1, "sending_ts_ms": int(round((t2_35 - timedelta(seconds=2)).timestamp() * 1000)), "msg": {"market_ticker": m2, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                    # Negative seq snapshot -> rejected
                    _raw_ws_line(session_id="s-r2", received_at_utc=(t2_35 - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": -1, "sending_ts_ms": int(round((t2_35 - timedelta(seconds=1)).timestamp() * 1000)), "msg": {"market_ticker": m2, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                    # Valid snapshot at T-35s -> submits order
                    _raw_ws_line(session_id="s-r2", received_at_utc=t2_35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=3, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t2_35.timestamp() * 1000)), "msg": {"market_ticker": m2, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                    # Fractional seq 2.9 delta at +300ms -> MUST NOT fill and MUST degrade book + increment gap count!
                    _raw_ws_line(session_id="s-r2", received_at_utc=(t2_35 + timedelta(milliseconds=300)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=4, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2.9, "sending_ts_ms": int(round((t2_35 + timedelta(milliseconds=300)).timestamp() * 1000)), "msg": {"market_ticker": m2, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
                    # Fresh snapshot at T-30s, then negative resting size delta (-999) -> MUST count gap!
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c2 - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=5, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 10, "sending_ts_ms": int(round((c2 - timedelta(seconds=30)).timestamp() * 1000)), "msg": {"market_ticker": m2, "yes_dollars_fp": [["0.9140", "10"]], "no_dollars_fp": []}}),
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c2 - timedelta(seconds=29, milliseconds=800)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=6, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 11, "sending_ts_ms": int(round((c2 - timedelta(seconds=29, milliseconds=800)).timestamp() * 1000)), "msg": {"market_ticker": m2, "side": "yes", "price_dollars": "0.9140", "delta_fp": "-999"}}),
                    # Missing delta_fp after another snapshot -> MUST NOT crash!
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c2 - timedelta(seconds=28)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=7, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 20, "sending_ts_ms": int(round((c2 - timedelta(seconds=28)).timestamp() * 1000)), "msg": {"market_ticker": m2, "yes_dollars_fp": [["0.9140", "10"]], "no_dollars_fp": []}}),
                    _raw_ws_line(session_id="s-r2", received_at_utc=(c2 - timedelta(seconds=27, milliseconds=800)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=8, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 21, "sending_ts_ms": int(round((c2 - timedelta(seconds=27, milliseconds=800)).timestamp() * 1000)), "msg": {"market_ticker": m2, "side": "yes", "price_dollars": "0.9140"}}),
                ]
            ),
            encoding="utf-8",
        )

        # M3: At exact timestamp t_tie, session A empty snapshot + session B eligible snapshot (mono=99) + session B reversal BRTI (mono=100)
        # B snapshot (mono=99) MUST run BEFORE B reversal BRTI (mono=100), submitting YES order just like B-only!
        ob3_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m3)}"
        ob3_dir.mkdir(parents=True, exist_ok=True)
        (ob3_dir / "orderbook_ws.jsonl").write_text(
            "".join(
                [
                    _raw_ws_line(session_id="sess-A", received_at_utc=t_tie.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=5000, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_tie.timestamp() * 1000)), "msg": {"market_ticker": m3, "yes_dollars_fp": [], "no_dollars_fp": []}}),
                    _raw_ws_line(session_id="sess-B", received_at_utc=t_tie.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=99, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_tie.timestamp() * 1000)), "msg": {"market_ticker": m3, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                ]
            ),
            encoding="utf-8",
        )

        # 1) Compare control_exp004 alone vs full 7-arm study on M1: both MUST give 0 fills ($0.0000 P&L)!
        rep_ctrl_only = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            arms=(DEFAULT_WS_REPLAY_ARMS[0],),
            until_utc=c1.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        rep_all_m1 = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            arms=DEFAULT_WS_REPLAY_ARMS,
            until_utc=c1.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert rep_ctrl_only["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_all_m1["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_ctrl_only["arms"]["control_exp004"]["total_net_pnl_usd"] == rep_all_m1["arms"]["control_exp004"]["total_net_pnl_usd"] == 0.0
        # Without series_metadata.jsonl, fee provenance MUST be flagged as assumed and control_equivalence_certified False!
        assert rep_all_m1["dataset_summary"]["control_equivalence_certified"] is False

        # 2) M2 malformed frames: 0 fills, >= 3 gap events counted, zero crashes!
        rep_m2 = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            since_utc=c2.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until_utc=c2.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert rep_m2["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_m2["dataset_summary"]["sequence_gap_events"] >= 3

        # 3) M3 cross-session tie: B snapshot (mono=99) runs BEFORE B tick (mono=100), so control submits 1 order!
        rep_m3 = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            since_utc=c3.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until_utc=c3.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert rep_m3["arms"]["control_exp004"]["orders_submitted"] == 1
        assert rep_m3["dataset_summary"]["cross_session_timestamp_ties"] >= 1

        # 4) Now write an explicit series_metadata.jsonl omitting fee_multiplier prior to M3:
        #    Must invalidate fee confirmation so M3 submits 0 orders and rejects with fee_multiplier_not_loaded!
        (brti_dir / "series_metadata.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "schema_version": 1,
                            "session_id": s_id,
                            "received_at_utc": (c3 - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            "monotonic_ns": 1,
                            "request": {"ok": True, "http_status": 200},
                            "data": {"series": {"ticker": "KXBTC15M"}},
                        }
                    )
                    for s_id in ("sess-A", "sess-B")
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        rep_m3_unconfirmed = run_ws_brti_replay_study(
            store=store,
            raw_dir=raw_dir,
            since_utc=c3.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until_utc=c3.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        assert rep_m3_unconfirmed["arms"]["control_exp004"]["orders_submitted"] == 0
        assert rep_m3_unconfirmed["arms"]["control_exp004"]["favorite_rejection_reasons"]["fee_multiplier_not_loaded"]["distinct_markets"] == 1
        assert rep_m3_unconfirmed["dataset_summary"]["fee_provenance_verified"] is True
        # Legacy raw lines without explicit batch_eval_boundary markers must withhold exact control certification:
        assert rep_m3_unconfirmed["dataset_summary"]["control_equivalence_certified"] is False

        # Remove series_metadata.jsonl and verify 3 additional mutation-killers:
        # (a) Equal-sequence delta (seq=1 snapshot -> seq=1 non-identical delta) MUST NOT fill!
        # (b) Valid-sequence SID change (sid=1, seq=1 snapshot -> sid=2, seq=2 delta) MUST NOT fill!
        # (c) BRTI quote-signature update (Astra R2 Blocker #4 signature.py trace) MUST enter at T-34.55s and fill +$7.6730 at T-34.25s!
        (brti_dir / "series_metadata.jsonl").unlink()
        c4 = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)
        c5 = datetime(2026, 12, 12, 19, 0, 0, tzinfo=timezone.utc)
        c6 = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
        m4, m5, m6 = "KXBTC15M-26DEC121000-00", "KXBTC15M-26DEC121100-00", "KXBTC15M-26DEC121200-00"
        store.upsert_markets(
            [
                {"ticker": m4, "status": "finalized", "result": "yes", "open_time": (c4 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c4.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"},
                {"ticker": m5, "status": "finalized", "result": "yes", "open_time": (c5 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c5.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"},
                {"ticker": m6, "status": "finalized", "result": "yes", "open_time": (c6 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": c6.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"},
            ]
        )
        extra_b: list[str] = []
        for base_c in (c4, c5, c6):
            vals_x: list[float] = []
            for idx, sec in enumerate(range(-180, 0)):
                ts_dt = base_c + timedelta(seconds=sec)
                avg60 = (sum(vals_x[-60:]) / min(60, len(vals_x))) if vals_x else 46200.0
                w_sz = min(60, len(vals_x))
                vals_x.append(46200.0)
                if base_c == c6 and sec == -36:
                    # Delayed BRTI receipt at T-35.20s so T-35.45s snapshot sees BRTI 1.55s old!
                    recv_dt = base_c - timedelta(seconds=35, milliseconds=200)
                elif base_c == c6 and sec == -35:
                    recv_dt = base_c - timedelta(seconds=34, milliseconds=970)
                else:
                    recv_dt = ts_dt + timedelta(milliseconds=1) if (base_c == c6 and sec == -37) else (ts_dt + timedelta(milliseconds=30))
                extra_b.append(
                    _raw_ws_line(
                        session_id="s-r2b",
                        received_at_utc=recv_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=10_000_000 + idx,
                        ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=2000 + idx),
                    )
                )
        with (brti_dir / "brti_ws.jsonl").open("a", encoding="utf-8") as fh:
            fh.writelines(extra_b)

        # (a) Equal-sequence delta (seq=1 snapshot -> seq=1 delta at +300ms): MUST degrade and NOT fill!
        ob4_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m4)}"
        ob4_dir.mkdir(parents=True, exist_ok=True)
        t4 = c4 - timedelta(seconds=35)
        (ob4_dir / "orderbook_ws.jsonl").write_text(
            _raw_ws_line(session_id="s-r2b", received_at_utc=t4.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t4.timestamp() * 1000)), "msg": {"market_ticker": m4, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}})
            + _raw_ws_line(session_id="s-r2b", received_at_utc=(t4 + timedelta(milliseconds=300)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 1, "sending_ts_ms": int(round((t4 + timedelta(milliseconds=300)).timestamp() * 1000)), "msg": {"market_ticker": m4, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
            encoding="utf-8",
        )
        rep_m4 = run_ws_brti_replay_study(store=store, raw_dir=raw_dir, since_utc=c4.strftime("%Y-%m-%dT%H:%M:%SZ"), until_utc=c4.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert rep_m4["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_m4["dataset_summary"]["sequence_gap_events"] == 1

        # (b) Valid-sequence SID change (sid=1, seq=1 snapshot -> sid=2, seq=2 delta at +300ms): MUST degrade and NOT fill!
        ob5_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m5)}"
        ob5_dir.mkdir(parents=True, exist_ok=True)
        t5 = c5 - timedelta(seconds=35)
        (ob5_dir / "orderbook_ws.jsonl").write_text(
            _raw_ws_line(session_id="s-r2b", received_at_utc=t5.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t5.timestamp() * 1000)), "msg": {"market_ticker": m5, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}})
            + _raw_ws_line(session_id="s-r2b", received_at_utc=(t5 + timedelta(milliseconds=300)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_delta", "sid": 2, "seq": 2, "sending_ts_ms": int(round((t5 + timedelta(milliseconds=300)).timestamp() * 1000)), "msg": {"market_ticker": m5, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
            encoding="utf-8",
        )
        rep_m5 = run_ws_brti_replay_study(store=store, raw_dir=raw_dir, since_utc=c5.strftime("%Y-%m-%dT%H:%M:%SZ"), until_utc=c5.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert rep_m5["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_m5["dataset_summary"]["sequence_gap_events"] == 1

        # (c) BRTI quote-signature trace (Astra R2 Blocker #4): enters at T-34.55s and fills +$7.6730 at T-34.25s!
        ob6_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(m6)}"
        ob6_dir.mkdir(parents=True, exist_ok=True)
        (ob6_dir / "orderbook_ws.jsonl").write_text(
            "".join(
                [
                    _raw_ws_line(session_id="s-r2b", received_at_utc=(c6 - timedelta(seconds=35, milliseconds=450)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((c6 - timedelta(seconds=35, milliseconds=450)).timestamp() * 1000)), "msg": {"market_ticker": m6, "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                    _raw_ws_line(session_id="s-r2b", received_at_utc=(c6 - timedelta(seconds=35, milliseconds=350)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round((c6 - timedelta(seconds=35, milliseconds=350)).timestamp() * 1000)), "msg": {"market_ticker": m6, "side": "no", "price_dollars": "0.0820", "delta_fp": "-250"}}),
                    _raw_ws_line(session_id="s-r2b", received_at_utc=(c6 - timedelta(seconds=34, milliseconds=850)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=3, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round((c6 - timedelta(seconds=34, milliseconds=850)).timestamp() * 1000)), "msg": {"market_ticker": m6, "side": "no", "price_dollars": "0.0820", "delta_fp": "250"}}),
                    _raw_ws_line(session_id="s-r2b", received_at_utc=(c6 - timedelta(seconds=34, milliseconds=550)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=4, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 4, "sending_ts_ms": int(round((c6 - timedelta(seconds=34, milliseconds=550)).timestamp() * 1000)), "msg": {"market_ticker": m6, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}),
                    _raw_ws_line(session_id="s-r2b", received_at_utc=(c6 - timedelta(seconds=34, milliseconds=250)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=5, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 5, "sending_ts_ms": int(round((c6 - timedelta(seconds=34, milliseconds=250)).timestamp() * 1000)), "msg": {"market_ticker": m6, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}),
                ]
            ),
            encoding="utf-8",
        )
        rep_m6 = run_ws_brti_replay_study(store=store, raw_dir=raw_dir, since_utc=c6.strftime("%Y-%m-%dT%H:%M:%SZ"), until_utc=c6.strftime("%Y-%m-%dT%H:%M:%SZ"))
        assert rep_m6["arms"]["control_exp004"]["orders_filled"] == 1
        assert rep_m6["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
    finally:
        store.close()


def test_astra63_r3_wal_checkpoint_consistency_and_atomic_output_toctou(tmp_path: Path) -> None:
    """Prove ReadOnlyReplayStore rejects torn checkpoint/WAL generations, reads uncommitted WALs, and detaches late hardlinks."""
    import hashlib
    import os
    import shutil
    import sqlite3
    from unittest.mock import patch

    from kalshi_btc_lab.ws_replay import (
        DEFAULT_WS_REPLAY_ARMS,
        ReadOnlyReplayStore,
        atomic_write_replay_output,
        run_ws_brti_replay_study,
        validate_ws_replay_output_path,
    )

    db_path = tmp_path / "state" / "kalshi_lab.sqlite3"
    raw_dir = tmp_path / "raw"
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"

    store = OperationalStore(db_path)
    store.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    store.close()

    brti_dir = raw_dir / "date=2026-12-12" / "market=_global"
    brti_dir.mkdir(parents=True, exist_ok=True)
    vals: list[float] = []
    b_lines: list[str] = []
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        b_lines.append(
            _raw_ws_line(
                session_id="s-wal",
                received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=1000 + idx,
                ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1),
            )
        )
    brti_file = brti_dir / "brti_ws.jsonl"
    brti_file.write_text("".join(b_lines), encoding="utf-8")

    ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
    ob_dir.mkdir(parents=True, exist_ok=True)
    t_sub = close_dt - timedelta(seconds=35)
    t_fill = t_sub + timedelta(milliseconds=300)
    (ob_dir / "orderbook_ws.jsonl").write_text(
        _raw_ws_line(
            session_id="s-wal",
            received_at_utc=t_sub.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            monotonic_ns=5000,
            ws_message={
                "type": "orderbook_snapshot",
                "sid": 1,
                "seq": 1,
                "sending_ts_ms": int(round(t_sub.timestamp() * 1000)),
                "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]},
            },
        )
        + _raw_ws_line(
            session_id="s-wal",
            received_at_utc=t_fill.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            monotonic_ns=5001,
            ws_message={
                "type": "orderbook_delta",
                "sid": 1,
                "seq": 2,
                "sending_ts_ms": int(round(t_fill.timestamp() * 1000)),
                "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"},
            },
        ),
        encoding="utf-8",
    )

    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE marker(v INTEGER)")
        writer.execute("INSERT INTO marker VALUES(0)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        # Commit result='no' ONLY to the live -wal file (main db still has result='yes', marker=0)
        writer.execute("UPDATE markets SET result='no' WHERE ticker=?", (tkr,))
        writer.commit()

        # 1) Stable WAL read MUST include the WAL frames (result='no' -> 1 loss, -$92.3270) and mutate 0 bytes in source dir
        inv_before = {
            p.relative_to(tmp_path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tmp_path.rglob("*")
            if p.is_file()
        }
        ro_stable = ReadOnlyReplayStore(db_path)
        try:
            rep_stable = run_ws_brti_replay_study(store=ro_stable, raw_dir=raw_dir, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
            assert rep_stable["arms"]["control_exp004"]["losses"] == 1
            assert rep_stable["arms"]["control_exp004"]["total_net_pnl_usd"] == -92.327
        finally:
            ro_stable.close()
        inv_after = {
            p.relative_to(tmp_path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in tmp_path.rglob("*")
            if p.is_file()
        }
        assert inv_before == inv_after

        # 2) Interleaved checkpoint + commit right after copying main DB MUST NOT yield mixed ('yes', 1) (+$7.6730)!
        orig_copyfile = shutil.copyfile

        def _interleave(src: object, dst: object, *args: Any, **kwargs: Any) -> Any:
            res = orig_copyfile(src, dst, *args, **kwargs)
            if Path(str(src)).resolve() == db_path.resolve():
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                writer.execute("UPDATE marker SET v=1")
                writer.commit()
            return res

        with patch.object(shutil, "copyfile", _interleave):
            ro_interleaved = ReadOnlyReplayStore(db_path)
            try:
                seen_pair = (
                    ro_interleaved._conn.execute("SELECT result FROM markets WHERE ticker=?", (tkr,)).fetchone()[0],
                    ro_interleaved._conn.execute("SELECT v FROM marker").fetchone()[0],
                )
                assert seen_pair in (("no", 0), ("no", 1)), f"Accepted impossible torn snapshot generation: {seen_pair}"
                rep_int = run_ws_brti_replay_study(store=ro_interleaved, raw_dir=raw_dir, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
                assert rep_int["arms"]["control_exp004"]["total_net_pnl_usd"] == -92.327
            finally:
                ro_interleaved.close()
    finally:
        writer.close()

    # 3) Post-validation hard-link TOCTOU: replacing dest with a hard-link to raw input before atomic_write_replay_output
    #    MUST leave the raw input byte-identical and detach dest onto a new inode!
    out_dest = tmp_path / "reports" / "replay_out.json"
    out_dest.parent.mkdir(parents=True, exist_ok=True)
    out_dest.write_text("initial", encoding="utf-8")
    validated = validate_ws_replay_output_path(out_dest, data_root=tmp_path, db_path=db_path, raw_dir=raw_dir)
    orig_brti_sha = hashlib.sha256(brti_file.read_bytes()).hexdigest()
    out_dest.unlink()
    os.link(brti_file, out_dest)
    atomic_write_replay_output(validated, '{"status":"ok"}\n')
    assert hashlib.sha256(brti_file.read_bytes()).hexdigest() == orig_brti_sha
    assert not os.path.samefile(brti_file, out_dest)
    assert out_dest.read_text(encoding="utf-8") == '{"status":"ok"}\n'


def test_astra63_r3_causal_fee_provenance_pending_orders_and_exits(tmp_path: Path) -> None:
    """Prove causal per-session/per-series fee timeline, pending order/exit retention across invalidation, and T-60s executable fill."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"

    def _build_base_case(root: Path, *, fee_row: str | None = "1", rev: bool = False) -> tuple[Path, Path]:
        db_p = root / "state" / "kalshi_lab.sqlite3"
        raw_p = root / "raw"
        st = OperationalStore(db_p)
        st.upsert_markets(
            [
                {
                    "ticker": tkr,
                    "status": "finalized",
                    "result": "no" if rev else "yes",
                    "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "strike_type": "greater_or_equal",
                    "floor_strike_text": "46000.00",
                    "expiration_value_text": "45800.00" if rev else "46200.00",
                    "fee_multiplier": fee_row,
                }
            ]
        )
        st.close()
        b_dir = raw_p / "date=2026-12-12" / "market=_global"
        b_dir.mkdir(parents=True, exist_ok=True)
        vals: list[float] = []
        b_lines: list[str] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            val_now = 45400.0 if (rev and sec >= -34) else 46200.0
            avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else val_now
            w_sz = min(60, len(vals))
            vals.append(val_now)
            b_lines.append(
                _raw_ws_line(
                    session_id="a",
                    received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    monotonic_ns=int(round((ts_dt + timedelta(milliseconds=30)).timestamp() * 1000)) * 1_000_000,
                    ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=val_now, avg60=avg60, window_size=w_sz, seq=idx + 1),
                )
            )
        (b_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")

        ob_d = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
        ob_d.mkdir(parents=True, exist_ok=True)
        t60 = close_dt - timedelta(seconds=60)
        t59 = close_dt - timedelta(seconds=59, milliseconds=600)
        t35 = close_dt - timedelta(seconds=35)
        t347 = close_dt - timedelta(seconds=34, milliseconds=700)
        (ob_d / "orderbook_ws.jsonl").write_text(
            "".join(
                [
                    _raw_ws_line(
                        session_id="a",
                        received_at_utc=t60.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=int(round(t60.timestamp() * 1000)) * 1_000_000,
                        ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t60.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}},
                    ),
                    _raw_ws_line(
                        session_id="a",
                        received_at_utc=t59.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=int(round(t59.timestamp() * 1000)) * 1_000_000,
                        ws_message={"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t59.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "0"}},
                    ),
                    _raw_ws_line(
                        session_id="a",
                        received_at_utc=t35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=int(round(t35.timestamp() * 1000)) * 1_000_000,
                        ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 3, "sending_ts_ms": int(round(t35.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}},
                    ),
                    _raw_ws_line(
                        session_id="a",
                        received_at_utc=t347.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        monotonic_ns=int(round(t347.timestamp() * 1000)) * 1_000_000,
                        ws_message={"type": "orderbook_delta", "sid": 1, "seq": 4, "sending_ts_ms": int(round(t347.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}},
                    ),
                ]
            ),
            encoding="utf-8",
        )
        return db_p, raw_p

    # 1) Empty, bad-date, future-day, other-session, and wrong-series metadata MUST NOT alter historical decisions!
    r1 = tmp_path / "prov1"
    db1, raw1 = _build_base_case(r1)
    s_file = raw1 / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl"

    def _run_ro(db_p: Path, raw_p: Path) -> dict[str, Any]:
        ro = ReadOnlyReplayStore(db_p)
        try:
            return run_ws_brti_replay_study(
                store=ro,
                raw_dir=raw_p,
                arms=(DEFAULT_WS_REPLAY_ARMS[0],),
                since_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                until_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        finally:
            ro.close()

    base_rep = _run_ro(db1, raw1)
    assert base_rep["arms"]["control_exp004"]["orders_filled"] == 1
    assert base_rep["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
    # Benchmark mutation killer & updated assumption label
    bench60 = base_rep["benchmarks"]["buy_market_favorite_at_60s"]
    assert bench60["execution_assumption"] == "instantaneous_100c_depth_walk_estimate_with_companion_broker_simulation"
    assert bench60["executable_simulated_fills"] == 1
    assert bench60["executable_total_net_pnl_usd"] == 7.673

    tomorrow = close_dt + timedelta(days=1)
    for bad_lines in [
        "",
        json.dumps({"received_at_utc": "not-a-date"}) + "\n",
        json.dumps({"session_id": "a", "received_at_utc": tomorrow.strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}) + "\n",
        json.dumps({"session_id": "other-sess", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}) + "\n",
        json.dumps({"session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXETH15M", "fee_multiplier": "2"}}}) + "\n",
    ]:
        s_file.write_text(bad_lines, encoding="utf-8")
        rep_i = _run_ro(db1, raw1)
        assert rep_i["arms"]["control_exp004"]["orders_filled"] == 1
        assert rep_i["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
        assert rep_i["dataset_summary"]["markets_with_assumed_fee_multiplier"] == 1
        assert rep_i["dataset_summary"]["control_equivalence_certified"] is False

    # Reconfirmed (1 -> None -> 2) before entry MUST trade at 2x ($7.1461) and NOT increment markets_skipped_unconfirmed_fee_multiplier!
    s_file.write_text(
        "\n".join(
            [
                json.dumps({"session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M"}}}),
                json.dumps({"session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=36)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 3, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    rep_reconf = _run_ro(db1, raw1)
    assert rep_reconf["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_reconf["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.1461
    assert rep_reconf["dataset_summary"]["markets_skipped_unconfirmed_fee_multiplier"] == 0

    # HTTP-200 series_metadata_fetch_failed health event for session 'a' MUST invalidate prior confirmation (kills 'health' mutation),
    # while HTTP-200 failure for 'other' session MUST NOT invalidate session 'a'!
    st_h = OperationalStore(db1)
    with patch("kalshi_btc_lab.storage.utc_iso", lambda: (close_dt - timedelta(seconds=35, milliseconds=500)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")):
        st_h.record_health_event(
            session_id="other-sess",
            severity="warning",
            source="kalshi_series",
            event_type="series_metadata_fetch_failed",
            message="other session bad 200",
            details={"http_status": 200},
        )
    st_h.close()
    assert _run_ro(db1, raw1)["arms"]["control_exp004"]["orders_filled"] == 1

    st_h2 = OperationalStore(db1)
    with patch("kalshi_btc_lab.storage.utc_iso", lambda: (close_dt - timedelta(seconds=35, milliseconds=500)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")):
        st_h2.record_health_event(
            session_id="a",
            severity="warning",
            source="kalshi_series",
            event_type="series_metadata_fetch_failed",
            message="active session bad 200",
            details={"http_status": 200},
        )
    st_h2.close()
    rep_health_inv = _run_ro(db1, raw1)
    assert rep_health_inv["arms"]["control_exp004"]["orders_submitted"] == 0
    assert rep_health_inv["dataset_summary"]["markets_skipped_unconfirmed_fee_multiplier"] == 1

    # Explicit series confirmation with market row fee_multiplier=None MUST still execute using series fee 2x!
    r_none = tmp_path / "prov_none_row"
    db_none, raw_none = _build_base_case(r_none, fee_row=None)
    (raw_none / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl").write_text(
        json.dumps({"session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}) + "\n",
        encoding="utf-8",
    )
    rep_none_row = _run_ro(db_none, raw_none)
    assert rep_none_row["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_none_row["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.1461

    # 2) Live KalshiWebSocketAdapter + PublicRestCollector equivalence on pending-order invalidation AND early-exit invalidation!
    for case_name, rev_flag, obs_times, fee_sched, exp_pnl in [
        ("pending_buy_inv", False, [(-35.0, "snap", 1), (-34.7, "delta", 2)], [(-200.0, "1"), (-34.9, "bad200")], 7.673),
        ("exit_pending_inv", True, [(-34.1, "snap", 1), (-33.8, "delta", 2), (-33.5, "delta", 3)], [(-200.0, "1"), (-33.7, "bad200")], -1.4773),
        ("exit_before_sub_inv", True, [(-35.0, "snap", 1), (-34.7, "delta", 2), (-33.5, "delta", 3)], [(-200.0, "1"), (-34.6, "bad200")], -1.4773),
    ]:
        c_root = tmp_path / case_name
        c_st = OperationalStore(c_root / "state" / "kalshi_lab.sqlite3")
        m_row = {
            "ticker": tkr,
            "status": "finalized",
            "result": "no" if rev_flag else "yes",
            "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "strike_type": "greater_or_equal",
            "floor_strike_text": "46000.00",
            "expiration_value_text": "45800.00" if rev_flag else "46200.00",
            "fee_multiplier": "1",
        }
        c_st.upsert_markets([m_row])
        with patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None: (dt or (close_dt - timedelta(minutes=15))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")):
            c_st.start_session("a", "paper_readonly", "public_rest+ws_if_configured", {})
        cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
        co = StrategyCoordinator(store=c_st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        wr = RawEventWriter(c_root / "raw", "a")

        class _FakeClient:
            resp: dict[str, Any] = {}

            async def get_series(self) -> dict[str, Any]:
                return self.resp

        f_client = _FakeClient()
        poller = PublicRestCollector(
            config=cfg,
            store=c_st,
            raw_writer=wr,
            parquet_analytics=None,
            session_id="a",
            client=f_client,  # type: ignore[arg-type]
            coordinator=co,
        )
        ad = KalshiWebSocketAdapter(cfg, c_st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
        ad.active_tickers = {tkr}

        timeline_events: list[tuple[datetime, str, Any]] = []
        vals_l: list[float] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            val_now = 45400.0 if (rev_flag and sec >= -34) else 46200.0
            avg60 = (sum(vals_l[-60:]) / min(60, len(vals_l))) if vals_l else val_now
            w_sz = min(60, len(vals_l))
            vals_l.append(val_now)
            r_dt = ts_dt + timedelta(milliseconds=30)
            timeline_events.append((r_dt, "brti", _brti_ws_envelope(ts_dt=ts_dt, value=val_now, avg60=avg60, window_size=w_sz, seq=idx + 1)))
        for off_s, kind_ob, seq_n in obs_times:
            r_dt = close_dt + timedelta(seconds=off_s)
            if kind_ob == "snap":
                env_ob = {"type": "orderbook_snapshot", "sid": 1, "seq": seq_n, "sending_ts_ms": int(round(r_dt.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]], "no_dollars_fp": [["0.0820", "250"]]}}
            else:
                env_ob = {"type": "orderbook_delta", "sid": 1, "seq": seq_n, "sending_ts_ms": int(round(r_dt.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}
            timeline_events.append((r_dt, "l2", env_ob))
        for off_f, f_val in fee_sched:
            timeline_events.append((close_dt + timedelta(seconds=off_f), "fee", f_val))
        timeline_events.sort(key=lambda item: item[0])

        now_holder = [0.0]
        fake_clock = SimpleNamespace(monotonic=lambda: now_holder[0])
        with patch("kalshi_btc_lab.collectors.ws_adapter.time", fake_clock):
            for ev_dt, ev_kind, payload in timeline_events:
                ts_s = ev_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                now_holder[0] = ev_dt.timestamp()
                if ev_kind == "fee":
                    with patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None, _s=ts_s: dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if dt else _s):
                        if payload == "bad200":
                            f_client.resp = {"ok": False, "http_status": 200, "received_at_utc": ts_s, "data": None}
                        else:
                            f_client.resp = {"ok": True, "http_status": 200, "received_at_utc": ts_s, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": str(payload)}}}
                        asyncio.run(poller.refresh_series_metadata())
                else:
                    ad.handle_ws_messages_batch([(json.dumps(payload), ts_s)], conn_tag="brti" if ev_kind == "brti" else "l2")
        co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        co.settle_market(tkr, outcome_yes=not rev_flag, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        live_pnl = round(float(sum(led.realized_net_proceeds_usd - led.committed_cash_usd for led in co.broker.episodes.values())), 4)
        wr.close()
        c_st.close()

        rep_case = _run_ro(c_root / "state" / "kalshi_lab.sqlite3", c_root / "raw")
        assert live_pnl == exp_pnl
        assert rep_case["arms"]["control_exp004"]["total_net_pnl_usd"] == exp_pnl, f"{case_name} diverged: {rep_case['arms']['control_exp004']}"
        assert rep_case["dataset_summary"]["control_equivalence_certified"] is True


def test_astra63_r3_malformed_frames_batches_subscription_sid_and_ui_states(tmp_path: Path) -> None:
    """Prove microsecond/overflow frame guards, 1-gap-per-degraded-period, batch boundaries, cross-ticker SID seq, 2-day sliding BRTI, and per-ticker UI headlines."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter, parse_cfbenchmarks_value_message
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.fair_value import BrtiRingBuffer
    from kalshi_btc_lab.orderbook import OrderBookState
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import (
        DEFAULT_WS_REPLAY_ARMS,
        ReadOnlyReplayStore,
        _iter_jsonl_records,
        _iter_merged_brti_stream,
        run_ws_brti_replay_study,
    )

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    sibling_tkr = "KXBTC15M-26DEC121145-00"

    # 1) Microsecond sending_ts_ms, Decimal overflow delta_fp="1e1000000", and consecutive invalid snapshots (1 gap per degraded period!)
    f_root = tmp_path / "frames"
    f_st = OperationalStore(f_root / "state" / "kalshi_lab.sqlite3")
    f_st.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    f_st.close()
    b_dir = f_root / "raw" / "date=2026-12-12" / "market=_global"
    b_dir.mkdir(parents=True, exist_ok=True)
    vals: list[float] = []
    b_lines: list[str] = []
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        b_lines.append(
            _raw_ws_line(
                session_id="s-f",
                received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=100 + idx,
                ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1),
            )
        )
    (b_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")
    ob_p = f_root / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    ob_p.parent.mkdir(parents=True, exist_ok=True)

    # 3 consecutive invalid snapshots -> 1 uninterrupted degraded period (sequence_gap_events == 1), NOT 3!
    ob_p.write_text(
        "".join(
            [
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=35)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((close_dt - timedelta(seconds=35)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["bad", "2"]], "no_dollars_fp": []}}),
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=34)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round((close_dt - timedelta(seconds=34)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["bad", "2"]], "no_dollars_fp": []}}),
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=33)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=3, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 3, "sending_ts_ms": int(round((close_dt - timedelta(seconds=33)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["bad", "2"]], "no_dollars_fp": []}}),
            ]
        ),
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(f_root / "state" / "kalshi_lab.sqlite3") as ro_f:
        rep_3inv = run_ws_brti_replay_study(store=ro_f, raw_dir=f_root / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_3inv["dataset_summary"]["sequence_gap_events"] == 1

    # Microsecond sending_ts_ms on snapshot & delta + "1e1000000" delta overflow at T-50s followed by valid recovery at T-32s -> MUST NOT crash and MUST recover!
    us_ts = int(round((close_dt - timedelta(seconds=52)).timestamp() * 1_000_000))
    t_rec = close_dt - timedelta(seconds=32)
    t_rec_fill = t_rec + timedelta(milliseconds=300)
    ob_p.write_text(
        "".join(
            [
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=52)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": us_ts, "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=51)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=2, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round((close_dt - timedelta(seconds=51)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                _raw_ws_line(session_id="s-f", received_at_utc=(close_dt - timedelta(seconds=50, milliseconds=800)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=3, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round((close_dt - timedelta(seconds=50, milliseconds=800)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.9140", "delta_fp": "1e1000000"}}),
                _raw_ws_line(session_id="s-f", received_at_utc=t_rec.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=4, ws_message={"type": "orderbook_snapshot", "sid": 1, "seq": 10, "sending_ts_ms": int(round(t_rec.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
                _raw_ws_line(session_id="s-f", received_at_utc=t_rec_fill.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=5, ws_message={"type": "orderbook_delta", "sid": 1, "seq": 11, "sending_ts_ms": int(round(t_rec_fill.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
            ]
        ),
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(f_root / "state" / "kalshi_lab.sqlite3") as ro_f2:
        rep_rec = run_ws_brti_replay_study(store=ro_f2, raw_dir=f_root / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_rec["dataset_summary"]["sequence_gap_events"] == 2
    assert rep_rec["arms"]["control_exp004"]["orders_filled"] == 1

    # 2) Batched L2 frames [[a(+0ms), b(+10ms)], [d(+255ms)]] AND cross-ticker contiguous subscription (seq=1 T, seq=2 sibling, seq=3 T)
    for mode_label, batch_groups, exp_fills, exp_gaps in [
        ("batched_defer", [[(0, tkr, "snap", 1), (10, tkr, "delta", 2)], [(255, tkr, "delta", 3)]], 0, 0),
        ("interleaved_sid", [[(0, tkr, "snap", 1)], [(100, sibling_tkr, "snap", 2)], [(300, tkr, "delta", 3)]], 1, 0),
        ("genuine_missing_seq", [[(0, tkr, "snap", 1)], [(300, tkr, "delta", 3)]], 0, 1),
    ]:
        b_root = tmp_path / mode_label
        b_st = OperationalStore(b_root / "state" / "kalshi_lab.sqlite3")
        m_row = {
            "ticker": tkr,
            "status": "finalized",
            "result": "yes",
            "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "strike_type": "greater_or_equal",
            "floor_strike_text": "46000.00",
            "expiration_value_text": "46200.00",
            "fee_multiplier": "1",
        }
        b_st.upsert_markets([m_row])
        cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
        co = StrategyCoordinator(store=b_st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        wr = RawEventWriter(b_root / "raw", "a")
        wr.append(
            stream="series_metadata",
            ticker=None,
            payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}},
            received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        co.set_fee_multiplier("1")
        ad = KalshiWebSocketAdapter(cfg, b_st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
        ad.active_tickers = {tkr}

        all_batches: list[tuple[datetime, str, list[tuple[str, str]]]] = []
        vals_b: list[float] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            avg60 = (sum(vals_b[-60:]) / min(60, len(vals_b))) if vals_b else 46200.0
            w_sz = min(60, len(vals_b))
            vals_b.append(46200.0)
            r_dt = ts_dt + timedelta(milliseconds=30)
            env_b = _brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)
            all_batches.append((r_dt, "brti", [(json.dumps(env_b), r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))]))

        t_base = close_dt - timedelta(seconds=35)
        for grp in batch_groups:
            frames_g: list[tuple[str, str]] = []
            last_dt = t_base
            for ms_off, tk_i, kind_i, seq_i in grp:
                f_dt = t_base + timedelta(milliseconds=ms_off)
                last_dt = f_dt
                if kind_i == "snap":
                    env_i = {"type": "orderbook_snapshot", "sid": 1, "seq": seq_i, "sending_ts_ms": int(round(f_dt.timestamp() * 1000)), "msg": {"market_ticker": tk_i, "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]], "no_dollars_fp": [["0.0820", "250"]]}}
                else:
                    env_i = {"type": "orderbook_delta", "sid": 1, "seq": seq_i, "sending_ts_ms": int(round(f_dt.timestamp() * 1000)), "msg": {"market_ticker": tk_i, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}
                frames_g.append((json.dumps(env_i), f_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")))
            all_batches.append((last_dt, "l2", frames_g))
        all_batches.sort(key=lambda item: item[0])

        now_b = [0.0]
        clock_b = SimpleNamespace(monotonic=lambda: now_b[0])
        with patch("kalshi_btc_lab.collectors.ws_adapter.time", clock_b):
            for b_dt, c_tag, f_list in all_batches:
                now_b[0] = b_dt.timestamp()
                ad.handle_ws_messages_batch(f_list, conn_tag=c_tag)
        co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        live_fills = sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0"))
        wr.close()
        b_st.close()

        with ReadOnlyReplayStore(b_root / "state" / "kalshi_lab.sqlite3") as ro_b:
            rep_b = run_ws_brti_replay_study(store=ro_b, raw_dir=b_root / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert live_fills == exp_fills
        assert rep_b["arms"]["control_exp004"]["orders_filled"] == exp_fills
        assert rep_b["dataset_summary"]["sequence_gap_events"] == exp_gaps
        assert rep_b["dataset_summary"]["control_equivalence_certified"] is True

    # 3) Sliding 2-partition raw BRTI stream across 12 daily partitions MUST open <= 2 streams simultaneously!
    s_raw = tmp_path / "scale_raw"
    for day_i in range(12):
        d_dt = close_dt + timedelta(days=day_i)
        d_dir = s_raw / d_dt.strftime("date=%Y-%m-%d") / "market=_global"
        d_dir.mkdir(parents=True, exist_ok=True)
        d_lines = [
            _raw_ws_line(
                session_id="s-scale",
                received_at_utc=(d_dt - timedelta(seconds=30 - k)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=k + 1,
                ws_message=_brti_ws_envelope(ts_dt=d_dt - timedelta(seconds=30 - k), value=46200.0, avg60=46200.0, window_size=60, seq=k + 1),
            )
            for k in range(30)
        ]
        (d_dir / "brti_ws.jsonl").write_text("".join(d_lines), encoding="utf-8")

    open_set: set[Path] = set()
    max_open = 0

    def _counting_iter(p: Path) -> Any:
        nonlocal max_open
        open_set.add(p)
        max_open = max(max_open, len(open_set))
        try:
            for item in _iter_jsonl_records(p):
                yield item
        finally:
            open_set.discard(p)

    diag_c = {"malformed_brti_frames": 0, "brti_receipts_loaded": 0, "backward_raw_brti_records": 0, "backward_raw_ob_records": 0, "cross_session_timestamp_ties": 0}
    with patch("kalshi_btc_lab.ws_replay._iter_jsonl_records", _counting_iter):
        merged_s = _iter_merged_brti_stream(
            raw_dir=s_raw,
            store=None,
            min_dt=close_dt - timedelta(hours=1),
            max_dt=close_dt + timedelta(days=11, seconds=10),
            diag_counters=diag_c,
        )
        first_s = next(merged_s)
        assert first_s is not None
        assert len(open_set) <= 2
        total_s = 1 + sum(1 for _ in merged_s)
    assert max_open <= 2
    assert total_s == 12 * 30

    # 4) Coordinator per-ticker status_dict()["paper_account"]["decision_ticker_state"] + dashboard.js wording
    ui_st = OperationalStore(tmp_path / "ui" / "kalshi_lab.sqlite3")
    ui_co = StrategyCoordinator(store=ui_st, policy=FAIR_VALUE_SETTLEMENT_POLICY)
    ui_co.set_fee_multiplier("1")
    ring_ui = BrtiRingBuffer()
    vals_u: list[float] = []
    for idx, sec in enumerate(range(-180, -24)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals_u[-60:]) / min(60, len(vals_u))) if vals_u else 46200.0
        w_sz = min(60, len(vals_u))
        vals_u.append(46200.0)
        p_u = parse_cfbenchmarks_value_message(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1), received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        ring_ui.append(source_ts_ms=p_u["source_ts_ms"], received_at_utc=p_u["received_at_utc"], value=p_u["value"], avg_60s_value=p_u["avg_60s_value"], avg_60s_window_size=p_u["avg_60s_window_size"])

    bk_ui = OrderBookState(ticker=tkr)
    t_u = close_dt - timedelta(seconds=24, milliseconds=800)
    env_u = {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_u.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}
    bk_ui.apply_ws_snapshot(env_u["msg"], seq=1, received_at_utc=t_u.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), envelope=env_u)
    ui_co.evaluate_live_tick(
        market_meta={"ticker": tkr, "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00"},
        book=bk_ui,
        decision_utc=t_u.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        brti_ring=ring_ui,
    )
    st_pending = ui_co.status_dict()["paper_account"]["decision_ticker_state"]
    assert st_pending["ticker"] == tkr and st_pending["has_pending_entry"] is True and st_pending["has_open_position"] is False

    ui_co.expire_stale_orders((close_dt - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    st_expired = ui_co.status_dict()["paper_account"]["decision_ticker_state"]
    assert st_expired["has_pending_entry"] is False and st_expired["last_episode_state"] == "cancelled_unfilled"
    ui_st.close()

    js_text = Path("src/kalshi_btc_lab/static/dashboard.js").read_text(encoding="utf-8")
    assert "decision_ticker_state" in js_text
    assert "Entry Unfilled" in js_text
    assert "pre-fee price cap" in js_text


def test_astra63_r4_within_copy_checkpoint_corrupt_cleanup_and_index_plan(tmp_path: Path) -> None:
    """Prove ReadOnlyReplayStore rejects within-copy empty-WAL checkpoints, rolls back hot journals, cleans up corrupt opens, and uses idx_brti_obs_received_at_id."""
    import shutil
    import sqlite3
    from unittest.mock import patch

    import pytest

    from kalshi_btc_lab.ws_replay import (
        DEFAULT_WS_REPLAY_ARMS,
        ReadOnlyReplayStore,
        _paginate_brti_sql_connection,
        run_ws_brti_replay_study,
    )

    db_path = tmp_path / "state" / "kalshi_lab.sqlite3"
    raw_dir = tmp_path / "raw"
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"

    store = OperationalStore(db_path)
    store.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    # Seed 50 BRTI observations and verify second-page EXPLAIN QUERY PLAN uses idx_brti_obs_received_at_id (kills omit_index mutation!)
    for idx in range(50):
        ts_dt = close_dt - timedelta(seconds=100 - idx)
        env_b = _brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=60, seq=idx + 1)
        store.insert_brti_observation(
            {
                "index_id": "BRTI",
                "channel": "cfbenchmarks_value",
                "source_ts_ms": int(round(ts_dt.timestamp() * 1000)),
                "received_at_utc": (ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "value": "46200.00",
                "raw_json": json.dumps(env_b),
            }
        )
    store.close()

    with ReadOnlyReplayStore(db_path) as ro_plan:
        sql_traces: list[str] = []
        ro_plan._conn.set_trace_callback(sql_traces.append)
        paged = list(
            _paginate_brti_sql_connection(
                ro_plan._conn,
                None,
                (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                page_size=20,
            )
        )
        ro_plan._conn.set_trace_callback(None)
        assert len(paged) == 50
        brti_queries = [q for q in sql_traces if "FROM brti_observations" in q]
        assert len(brti_queries) >= 2
        plan_rows = [str(r[3]) for r in ro_plan._conn.execute("EXPLAIN QUERY PLAN " + brti_queries[1]).fetchall()]
        assert any("idx_brti_obs_received_at_id" in p for p in plan_rows), f"Expected indexed keyset plan, got {plan_rows}"

    b_dir = raw_dir / "date=2026-12-12" / "market=_global"
    b_dir.mkdir(parents=True, exist_ok=True)
    vals: list[float] = []
    b_lines: list[str] = []
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        b_lines.append(
            _raw_ws_line(
                session_id="a",
                received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=1000 + idx,
                ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1),
            )
        )
    (b_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")
    (b_dir / "series_metadata.jsonl").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": "a",
                "received_at_utc": (close_dt - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "monotonic_ns": 1,
                "request": {"ok": True, "http_status": 200},
                "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ob_dir = raw_dir / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
    ob_dir.mkdir(parents=True, exist_ok=True)
    t_sub = close_dt - timedelta(seconds=35)
    t_fill = t_sub + timedelta(milliseconds=300)
    (ob_dir / "orderbook_ws.jsonl").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": "a",
                "received_at_utc": t_sub.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "monotonic_ns": 5000,
                "batch_eval_boundary": True,
                "ws_message": {
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 1,
                    "sending_ts_ms": int(round(t_sub.timestamp() * 1000)),
                    "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]},
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "schema_version": 1,
                "session_id": "a",
                "received_at_utc": t_fill.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "monotonic_ns": 5001,
                "batch_eval_boundary": True,
                "ws_message": {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 2,
                    "sending_ts_ms": int(round(t_fill.timestamp() * 1000)),
                    "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 1) Within-copy WAL transaction + TRUNCATE checkpoint after reading first 1 MiB (empty WAL before AND after!)
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        ins_sql = "INSERT INTO data_health_events(session_id,created_at_utc,severity,event_type,source,message,details_json) VALUES(?,?,?,?,?,?,?)"
        writer.executemany(
            ins_sql,
            [("a", (close_dt - timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ"), "info", "pad", "test", "x" * 3000, "{}")] * 640,
        )
        hid = writer.execute(
            ins_sql,
            ("a", (close_dt - timedelta(seconds=36)).strftime("%Y-%m-%dT%H:%M:%SZ"), "warning", "series_metadata_fetch_failed", "kalshi_series", "inv", '{"http_status":200}'),
        ).lastrowid
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

        real_copy = shutil.copyfile
        paused_once = False

        def _within_copy_hook(src: object, dst: object, *args: Any, **kwargs: Any) -> Any:
            nonlocal paused_once
            if Path(str(src)).resolve() != db_path.resolve() or paused_once:
                return real_copy(src, dst, *args, **kwargs)
            paused_once = True
            with open(str(src), "rb") as f_in, open(str(dst), "wb") as f_out:
                f_out.write(f_in.read(1024 * 1024))
                # Commit BOTH result='no' (in first MiB) and http_status=503 (after first MiB), then TRUNCATE WAL back to 0!
                writer.execute("UPDATE markets SET result='no' WHERE ticker=?", (tkr,))
                writer.execute("UPDATE data_health_events SET details_json='{\"http_status\":503}' WHERE id=?", (hid,))
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                shutil.copyfileobj(f_in, f_out)
            return dst

        with patch.object(shutil, "copyfile", _within_copy_hook):
            with ReadOnlyReplayStore(db_path) as ro_mid:
                res_seen = ro_mid._conn.execute("SELECT result FROM markets WHERE ticker=?", (tkr,)).fetchone()[0]
                http_seen = json.loads(
                    ro_mid._conn.execute("SELECT details_json FROM data_health_events WHERE id=?", (hid,)).fetchone()[0]
                )["http_status"]
                assert (res_seen, http_seen) in (("yes", 200), ("no", 503)), f"Accepted impossible torn pair: {(res_seen, http_seen)}"
                rep_mid = run_ws_brti_replay_study(store=ro_mid, raw_dir=raw_dir, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
                assert rep_mid["arms"]["control_exp004"]["total_net_pnl_usd"] == -92.327
    finally:
        writer.close()

    # 2) Corrupt database constructor failure MUST close candidate and remove temp directory cleanly (no WinError 32!)
    import tempfile as _tf

    priv_snap = tmp_path / "priv_snap_tmp"
    priv_snap.mkdir(parents=True, exist_ok=True)
    bad_db = tmp_path / "corrupt.sqlite3"
    bad_db.write_bytes(b"corrupt-non-sqlite-bytes" * 400)
    with patch.dict(os.environ, {"TMPDIR": str(priv_snap), "TEMP": str(priv_snap), "TMP": str(priv_snap)}), patch.object(_tf, "tempdir", str(priv_snap)):
        before_snaps = set(priv_snap.glob("kbl_ro_snap_*"))
        with pytest.raises(sqlite3.DatabaseError):
            ReadOnlyReplayStore(bad_db)
        after_snaps = set(priv_snap.glob("kbl_ro_snap_*"))
    assert after_snaps - before_snaps == set()


def test_astra63_r4_cross_stream_order_processing_delay_subscription_and_evidence(tmp_path: Path) -> None:
    """Prove cross-stream burst ordering, monotonic processing delay, sibling gap propagation, fee attribution, same-day BRTI merge, malformed isolation, and UI terminal states."""
    import asyncio
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import patch

    import pytest

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter, parse_cfbenchmarks_value_message
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.fair_value import BrtiRingBuffer
    from kalshi_btc_lab.orderbook import OrderBookState
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import (
        DEFAULT_WS_REPLAY_ARMS,
        ReadOnlyReplayStore,
        ReplayArchiveError,
        _iter_merged_brti_stream,
        run_ws_brti_replay_study,
    )

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"

    def _run_adapter_vs_replay(
        case_dir: Path,
        *,
        l2_batches: list[tuple[float | None, list[dict[str, Any]]]],
        same_utc_bad200_at: float | None = None,
    ) -> tuple[float, int, dict[str, Any]]:
        st = OperationalStore(case_dir / "state" / "kalshi_lab.sqlite3")
        m_row = {
            "ticker": tkr,
            "status": "finalized",
            "result": "yes",
            "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "strike_type": "greater_or_equal",
            "floor_strike_text": "46000.00",
            "expiration_value_text": "46200.00",
            "fee_multiplier": "1",
        }
        st.upsert_markets([m_row])
        with patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None: (dt or (close_dt - timedelta(minutes=15))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")):
            st.start_session("a", "paper_readonly", "public_rest+ws_if_configured", {})
        cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
        co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        wr = RawEventWriter(case_dir / "raw", "a")

        class _FakeClient:
            resp: dict[str, Any] = {}

            async def get_series(self) -> dict[str, Any]:
                return self.resp

        fc = _FakeClient()
        poller = PublicRestCollector(config=cfg, store=st, raw_writer=wr, parquet_analytics=None, session_id="a", client=fc, coordinator=co)  # type: ignore[arg-type]
        t_init = (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None, _s=t_init: dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if dt else _s):
            fc.resp = {"ok": True, "http_status": 200, "received_at_utc": t_init, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}
            asyncio.run(poller.refresh_series_metadata())

        ad = KalshiWebSocketAdapter(cfg, st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
        ad.active_tickers = {tkr}

        sched: list[tuple[datetime, int, str, Any]] = []
        vals: list[float] = []
        ord_n = 0
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
            w_sz = min(60, len(vals))
            vals.append(46200.0)
            r_dt = ts_dt + timedelta(milliseconds=30)
            ord_n += 1
            sched.append((r_dt, ord_n, "brti", (_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1), r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))))

        for proc_off, grp in l2_batches:
            ord_n += 1
            last_recv = parse_utc(grp[-1]["received_at_utc"])
            assert last_recv is not None
            proc_dt = (close_dt + timedelta(seconds=proc_off)) if proc_off is not None else last_recv
            sched.append((proc_dt, ord_n, "l2", [(json.dumps(x["ws_message"]), x["received_at_utc"]) for x in grp]))

        if same_utc_bad200_at is not None:
            ord_n += 1
            bad_dt = close_dt + timedelta(seconds=same_utc_bad200_at)
            sched.append((bad_dt, ord_n, "bad200", bad_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")))

        sched.sort(key=lambda item: (item[0], item[1]))
        now_box = [0.0]
        clock = SimpleNamespace(monotonic=lambda: now_box[0])
        with patch("kalshi_btc_lab.collectors.ws_adapter.time", clock):
            for p_dt, _, kind, payload in sched:
                now_box[0] = p_dt.timestamp()
                if kind == "brti":
                    ad.handle_ws_message(json.dumps(payload[0]), received_at_utc=payload[1], conn_tag="brti")
                elif kind == "l2":
                    ad.handle_ws_messages_batch(payload, conn_tag="l2")
                elif kind == "bad200":
                    with patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None, _s=payload: dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if dt else _s):
                        fc.resp = {"ok": False, "http_status": 200, "received_at_utc": payload, "data": None}
                        asyncio.run(poller.refresh_series_metadata())

        co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        live_pnl = round(float(sum(led.realized_net_proceeds_usd - led.committed_cash_usd for led in co.broker.episodes.values())), 4)
        live_fills = sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0"))
        live_states = [o.state for o in co.broker.orders.values()]
        wr.close()
        st.close()

        with ReadOnlyReplayStore(case_dir / "state" / "kalshi_lab.sqlite3") as ro:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=case_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert len(live_states) == rep["arms"]["control_exp004"]["orders_submitted"]
        return live_pnl, live_fills, rep

    def _mk_snap(off_s: float, seq_n: int = 1, tk: str = tkr, no_levels: list[list[str]] | None = None) -> dict[str, Any]:
        dt = close_dt + timedelta(seconds=off_s)
        return {
            "received_at_utc": dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "ws_message": {
                "type": "orderbook_snapshot",
                "sid": 1,
                "seq": seq_n,
                "sending_ts_ms": int(round(dt.timestamp() * 1000)),
                "msg": {
                    "market_ticker": tk,
                    "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]],
                    "no_dollars_fp": [["0.0820", "250"]] if no_levels is None else no_levels,
                },
            },
        }

    def _mk_delta(off_s: float, seq_n: int, side: str = "yes", price: str = "0.5000", delta_fp: str = "5", tk: str = tkr) -> dict[str, Any]:
        dt = close_dt + timedelta(seconds=off_s)
        return {
            "received_at_utc": dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "ws_message": {
                "type": "orderbook_delta",
                "sid": 1,
                "seq": seq_n,
                "sending_ts_ms": int(round(dt.timestamp() * 1000)),
                "msg": {"market_ticker": tk, "side": side, "price_dollars": price, "delta_fp": delta_fp},
            },
        }

    # 1) BRTI at +30ms (-34.970) processed BEFORE queued [+0ms snap, +50ms delta] batch, followed by +290ms delta -> 0 fills in BOTH!
    lp1, lf1, rep1 = _run_adapter_vs_replay(
        tmp_path / "burst_span",
        l2_batches=[(None, [_mk_snap(-35.0, 1), _mk_delta(-34.95, 2)]), (None, [_mk_delta(-34.71, 3)])],
    )
    assert (lp1, lf1) == (0.0, 0)
    assert rep1["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep1["dataset_summary"]["control_equivalence_certified"] is True

    # 2) Processing delay: snap(-35.80, no ask) processed at -35.60, delta(-35.50, ask appears) at -35.50 (100ms < 250ms coalesce!), delta(-35.20) at -35.20 -> 0 fills!
    lp2, lf2, rep2 = _run_adapter_vs_replay(
        tmp_path / "proc_delay",
        l2_batches=[
            (-35.60, [_mk_snap(-35.80, 1, no_levels=[])]),
            (-35.50, [_mk_delta(-35.50, 2, side="no", price="0.0820", delta_fp="250")]),
            (-35.20, [_mk_delta(-35.20, 3)]),
        ],
    )
    assert (lp2, lf2) == (0.0, 0)
    assert rep2["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep2["dataset_summary"]["control_equivalence_certified"] is True

    # 3) Subscription continuity: future_sibling_tie, future sibling +10ms (kills ignore_sibling_bounds!), sibling_gap_invisible, duplicate delta, and trailing sibling gap with no local jump!
    for sub_name, sub_batches in [
        ("future_sib_tie", [(None, [_mk_snap(-35.0, 1)]), (None, [_mk_delta(-34.7, 3)]), (None, [_mk_snap(-34.7, 2, tk=other_tkr)])]),
        ("future_sib_10ms", [(None, [_mk_snap(-35.0, 1)]), (None, [_mk_delta(-34.7, 3)]), (None, [_mk_snap(-34.69, 2, tk=other_tkr)])]),
        ("sib_gap_invis", [(None, [_mk_snap(-35.0, 1)]), (None, [_mk_snap(-34.9, 4, tk=other_tkr)]), (None, [_mk_delta(-34.7, 2)])]),
        ("duplicate_delta", [(None, [_mk_snap(-35.0, 1)]), (None, [_mk_delta(-34.7, 1)])]),
        ("sib_gap_no_local_jump", [(None, [_mk_snap(-35.0, 1)]), (None, [_mk_snap(-34.85, 4, tk=other_tkr)])]),
    ]:
        lps, lfs, reps = _run_adapter_vs_replay(tmp_path / sub_name, l2_batches=sub_batches)
        assert (lps, lfs) == (0.0, 0)
        assert reps["arms"]["control_exp004"]["orders_filled"] == 0
        assert reps["dataset_summary"]["sequence_gap_events"] >= 1

    # 4) Same-UTC health-only HTTP-200 failure AFTER submission (plus fee_tie mutation killer with monotonic ties on both sides!)
    lph, lfh, reph = _run_adapter_vs_replay(
        tmp_path / "same_utc_health_after",
        l2_batches=[(None, [_mk_snap(-35.0, 1)]), (None, [_mk_delta(-34.7, 2)])],
        same_utc_bad200_at=-35.0,
    )
    assert (lph, lfh) == (7.673, 1)
    assert reph["arms"]["control_exp004"]["orders_filled"] == 1
    assert reph["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673

    # Direct same-UTC monotonic tie test (kills 'fee_tie' mutation) + missing session/series attribution + missing-book certification guard:
    tie_dir = tmp_path / "fee_tie_and_missing"
    shutil_copy_db = tmp_path / "same_utc_health_after" / "state" / "kalshi_lab.sqlite3"
    (tie_dir / "state").mkdir(parents=True, exist_ok=True)
    import shutil as _sh

    _sh.copyfile(shutil_copy_db, tie_dir / "state" / "kalshi_lab.sqlite3")
    _sh.copytree(tmp_path / "same_utc_health_after" / "raw", tie_dir / "raw")
    # Clear health table and test raw series_metadata monotonic tie (mono after snap vs mono before snap) & unattributed 2x record
    import sqlite3 as _sq

    with _sq.connect(tie_dir / "state" / "kalshi_lab.sqlite3") as c_tie:
        c_tie.execute("DELETE FROM data_health_events")
        c_tie.commit()
    ob_tie_file = tie_dir / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    first_ob_rec = json.loads(ob_tie_file.read_text(encoding="utf-8").splitlines()[0])
    snap_mono = int(first_ob_rec["monotonic_ns"])
    snap_utc = str(first_ob_rec["received_at_utc"])
    s_meta_file = tie_dir / "raw" / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl"
    # Confirm 1x at -200, unscoped 2x at -100 (MUST be ignored!), and same-UTC invalidation at snap_mono + 100 (AFTER snap -> MUST still fill 1x = 7.673!)
    s_meta_file.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"schema_version": 1, "received_at_utc": (close_dt - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2, "request": {"ok": True, "http_status": 200}, "data": {"series": {"fee_multiplier": "2"}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": snap_utc, "monotonic_ns": snap_mono + 100, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(tie_dir / "state" / "kalshi_lab.sqlite3") as ro_t:
        rep_tie_after = run_ws_brti_replay_study(store=ro_t, raw_dir=tie_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_tie_after["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_tie_after["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673

    # Stripping ONLY batch_eval_boundary markers while keeping verified fees & causal clocks MUST withhold certification (kills legacy_cert!)
    orig_ob_lines = [json.loads(ln) for ln in ob_tie_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for obj in orig_ob_lines:
        obj.pop("batch_eval_boundary", None)
    ob_tie_file.write_text("\n".join(json.dumps(obj) for obj in orig_ob_lines) + "\n", encoding="utf-8")
    s_meta_file.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(tie_dir / "state" / "kalshi_lab.sqlite3") as ro_nb:
        rep_nobatch = run_ws_brti_replay_study(store=ro_nb, raw_dir=tie_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_nobatch["dataset_summary"]["fee_provenance_verified"] is True
    assert rep_nobatch["dataset_summary"]["control_equivalence_certified"] is False

    # Mixed T-70 assumed fee then T-40 invalidation across all 7 arms MUST independently count BOTH assumed and skipped!
    with _sq.connect(tie_dir / "state" / "kalshi_lab.sqlite3") as c_tie2:
        c_tie2.execute("DELETE FROM collector_sessions")
        c_tie2.commit()
    s_meta_file.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 10, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M"}}}) + "\n",
        encoding="utf-8",
    )
    ob_tie_file.write_text(
        "\n".join(
            json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": x["received_at_utc"], "batch_eval_boundary": True, "ws_message": x["ws_message"]})
            for x in [_mk_snap(-70.0, 1), _mk_snap(-35.0, 2), _mk_delta(-34.7, 3)]
        )
        + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(tie_dir / "state" / "kalshi_lab.sqlite3") as ro_mix:
        rep_mix = run_ws_brti_replay_study(store=ro_mix, raw_dir=tie_dir / "raw")
    assert rep_mix["dataset_summary"]["markets_with_assumed_fee_multiplier"] == 1
    assert rep_mix["dataset_summary"]["markets_skipped_unconfirmed_fee_multiplier"] == 1
    assert rep_mix["dataset_summary"]["fee_provenance_verified"] is False
    assert rep_mix["dataset_summary"]["control_equivalence_certified"] is False

    # Removing the orderbook file & series_metadata MUST NOT certify control_equivalence_certified or fee_provenance_verified!
    ob_tie_file.unlink()
    s_meta_file.unlink()
    with ReadOnlyReplayStore(tie_dir / "state" / "kalshi_lab.sqlite3") as ro_empty:
        rep_no_ob = run_ws_brti_replay_study(store=ro_empty, raw_dir=tie_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_no_ob["dataset_summary"]["fee_provenance_verified"] is False
    assert rep_no_ob["dataset_summary"]["control_equivalence_certified"] is False

    # 5) Same-day overlapping .jsonl.gz + .jsonl BRTI receipts MUST merge by receipt time before deduplication!
    ov_dir = tmp_path / "same_day_brti_overlap" / "date=2026-12-12" / "market=_global"
    ov_dir.mkdir(parents=True, exist_ok=True)
    t_dup = close_dt - timedelta(seconds=35)
    # Late duplicate (25.900, value=45000) in .gz, earlier duplicate (25.050, value=46200) in .jsonl -> 46200 MUST win!
    with gzip.open(ov_dir / "brti_ws.jsonl.gz", "wt", encoding="utf-8") as gz_f:
        gz_f.write(
            _raw_ws_line(
                session_id="a",
                received_at_utc=(t_dup + timedelta(milliseconds=900)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                monotonic_ns=200,
                ws_message=_brti_ws_envelope(ts_dt=t_dup, value=45000.0, avg60=45000.0, window_size=60, seq=1),
            )
        )
    (ov_dir / "brti_ws.jsonl").write_text(
        _raw_ws_line(
            session_id="a",
            received_at_utc=(t_dup + timedelta(milliseconds=50)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            monotonic_ns=100,
            ws_message=_brti_ws_envelope(ts_dt=t_dup, value=46200.0, avg60=46200.0, window_size=60, seq=2),
        ),
        encoding="utf-8",
    )
    dc = {"malformed_brti_frames": 0, "brti_receipts_loaded": 0, "backward_raw_brti_records": 0, "backward_raw_ob_records": 0, "cross_session_timestamp_ties": 0}
    merged_dup = list(_iter_merged_brti_stream(raw_dir=tmp_path / "same_day_brti_overlap", store=None, min_dt=close_dt - timedelta(hours=1), max_dt=close_dt, diag_counters=dc))
    assert len(merged_dup) == 1 and float(merged_dup[0].value) == 46200.0

    # 6) Malformed lines (4400-digit integer, invalid UTF-8 0x80, BRTI "1e200") isolated + truncated gzip raises ReplayArchiveError!
    bad_dir = tmp_path / "bad_records" / "date=2026-12-12" / "market=_global"
    bad_dir.mkdir(parents=True, exist_ok=True)
    good_brti = _raw_ws_line(
        session_id="a",
        received_at_utc=(close_dt - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        monotonic_ns=300,
        ws_message=_brti_ws_envelope(ts_dt=close_dt - timedelta(seconds=20), value=46200.0, avg60=46200.0, window_size=60, seq=3),
    ).encode("utf-8")
    huge_int_line = b'{"received_at_utc":"2026-12-12T19:59:10Z","ws_message":{"type":"cfbenchmarks_value","msg":{"window_size":' + (b"9" * 4400) + b"}}}\n"
    bad_utf8_line = b'{"received_at_utc":"2026-12-12T19:59:11Z","ws_message":"\x80"}\n'
    extreme_val_line = _raw_ws_line(
        session_id="a",
        received_at_utc=(close_dt - timedelta(seconds=25)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        monotonic_ns=250,
        ws_message=_brti_ws_envelope(ts_dt=close_dt - timedelta(seconds=25), value=1e200, avg60=46200.0, window_size=60, seq=2),
    ).encode("utf-8")
    (bad_dir / "brti_ws.jsonl").write_bytes(huge_int_line + bad_utf8_line + extreme_val_line + good_brti)
    dc2 = {"malformed_brti_frames": 0, "brti_receipts_loaded": 0, "backward_raw_brti_records": 0, "backward_raw_ob_records": 0, "cross_session_timestamp_ties": 0}
    survived = list(_iter_merged_brti_stream(raw_dir=tmp_path / "bad_records", store=None, min_dt=close_dt - timedelta(hours=1), max_dt=close_dt, diag_counters=dc2))
    assert len(survived) == 1 and dc2["malformed_brti_frames"] == 3

    trunc_dir = tmp_path / "trunc_gz" / "date=2026-12-12" / "market=_global"
    trunc_dir.mkdir(parents=True, exist_ok=True)
    (trunc_dir / "brti_ws.jsonl.gz").write_bytes(gzip.compress(good_brti)[:-8])
    with pytest.raises(ReplayArchiveError):
        list(_iter_merged_brti_stream(raw_dir=tmp_path / "trunc_gz", store=None, min_dt=close_dt - timedelta(hours=1), max_dt=close_dt, diag_counters=dc2))

    # 7) Dashboard post-HOLD expiry ("Entry Unfilled") and post-EXIT expiry -> settlement ("Holding YES" then "Settled YES", NOT "Cashed Out YES"!)
    ui_st = OperationalStore(tmp_path / "ui_r4" / "kalshi_lab.sqlite3")
    ui_co = StrategyCoordinator(store=ui_st, policy=FAIR_VALUE_SETTLEMENT_POLICY)
    ui_co.set_fee_multiplier("1")
    ring_u = BrtiRingBuffer()
    vals_u: list[float] = []
    for idx, sec in enumerate(range(-180, -24)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals_u[-60:]) / min(60, len(vals_u))) if vals_u else 46200.0
        w_sz = min(60, len(vals_u))
        vals_u.append(46200.0)
        pu = parse_cfbenchmarks_value_message(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1), received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        ring_u.append(source_ts_ms=pu["source_ts_ms"], received_at_utc=pu["received_at_utc"], value=pu["value"], avg_60s_value=pu["avg_60s_value"], avg_60s_window_size=pu["avg_60s_window_size"])
    bk_u = OrderBookState(ticker=tkr)
    m_meta = {"ticker": tkr, "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00"}
    for off_u, seq_u in [(-24.8, 1), (-24.7, 2)]:
        du = close_dt + timedelta(seconds=off_u)
        eu = {"type": "orderbook_snapshot", "sid": 1, "seq": seq_u, "sending_ts_ms": int(round(du.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}
        bk_u.apply_ws_snapshot(eu["msg"], seq=seq_u, received_at_utc=du.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), envelope=eu)
        ui_co.evaluate_live_tick(market_meta=m_meta, book=bk_u, decision_utc=du.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), brti_ring=ring_u)
    ui_co.expire_stale_orders((close_dt - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    hold_expired_status = ui_co.status_dict()
    ui_st.close()

    js_probe = (
        "const fs=require('fs');"
        "const src=fs.readFileSync('src/kalshi_btc_lab/static/dashboard.js','utf8').split('\\nrefresh();')[0];"
        "const fn=new Function(src+'; return explainBotState;')();"
        f"const s1={json.dumps(hold_expired_status, default=str)};"
        "const r1=fn(s1.latest_decision,s1.policy,s1.qualification_gate,20.0,s1.paper_account);"
        "const r2=fn({ticker:'T',action:'EXIT',side:'yes'},s1.policy,s1.qualification_gate,20.0,{open_episodes_count:1,decision_ticker_state:{ticker:'T',has_open_position:true,has_pending_entry:false,has_pending_exit:false,last_episode_state:'open',last_episode_filled:true,last_episode_exit_reason:null}});"
        "const r3=fn({ticker:'T',action:'EXIT',side:'yes'},s1.policy,s1.qualification_gate,0.0,{open_episodes_count:0,closed_episodes_count:1,decision_ticker_state:{ticker:'T',has_open_position:false,has_pending_entry:false,has_pending_exit:false,last_episode_state:'closed',last_episode_filled:true,last_episode_exit_reason:'market_settlement'}});"
        "console.log(JSON.stringify([r1.pill[0], r2.pill[0], r3.pill[0]]));"
    )
    node_out = subprocess.check_output(["node", "-e", js_probe], text=True).strip()
    assert json.loads(node_out) == ["Entry Unfilled", "Holding YES", "Settled YES"]


@contextmanager
def _snapshot_race(db: Path, checkpoint: Callable[[], None], points: list[str]) -> Iterator[None]:
    """Change the DB after the first MiB of each pass and restore it between passes."""
    from kalshi_btc_lab import ws_replay

    copy_file = shutil.copyfile
    hash_file = ws_replay._sha256_file_and_prefix

    def copy(src: Path, dst: Path) -> Path:
        if src != db.resolve() or points:
            return copy_file(src, dst)
        with src.open("rb") as reader, dst.open("wb") as writer:
            assert writer.write(reader.read(1 << 20)) == 1 << 20
            checkpoint()
            points.append("copy")
            shutil.copyfileobj(reader, writer)
        return dst

    def digest(path: Path, prefix_len: int = 100) -> tuple[int, bytes, str]:
        if len(points) == 1 and path.name == "snapshot.sqlite3":
            checkpoint()
            points.append("between")
        if len(points) == 2 and path == db.resolve():
            with path.open("rb") as reader:
                read = reader.read

                def read_chunk(size: int) -> bytes:
                    chunk = read(size)
                    if len(points) == 2 and reader.tell() == 1 << 20:
                        checkpoint()
                        points.append("hash")
                    return chunk

                with patch.object(Path, "open", return_value=reader), patch.object(reader, "read", read_chunk):
                    return hash_file(path, prefix_len)
        return hash_file(path, prefix_len)

    with patch.object(shutil, "copyfile", copy), patch.object(ws_replay, "_sha256_file_and_prefix", digest):
        yield


def test_r5_sqlite_delete_mode_journal_recovery_and_double_checkpoint_barrier(tmp_path: Path) -> None:
    """Recover a spilled rollback journal and reject a matching pair of torn reads."""
    import hashlib

    from kalshi_btc_lab.ws_replay import ReadOnlyReplayStore

    # 1) DELETE-mode cache spill rollback recovery without touching source files (kills journal_recovery!)
    del_db = tmp_path / "delete_spill.sqlite3"
    src_conn = sqlite3.connect(del_db)
    try:
        src_conn.execute("PRAGMA journal_mode=DELETE").fetchall()
        src_conn.execute("CREATE TABLE markets(ticker TEXT PRIMARY KEY, result TEXT)")
        src_conn.execute("CREATE TABLE marker(v INTEGER)")
        src_conn.execute("CREATE TABLE ballast(k INTEGER PRIMARY KEY, v TEXT)")
        src_conn.execute("INSERT INTO markets VALUES('KXBTC15M-26DEC121200-00', 'yes')")
        src_conn.execute("INSERT INTO marker VALUES(0)")
        src_conn.executemany("INSERT INTO ballast(v) VALUES(?)", [("a" * 3000,)] * 150)
        src_conn.commit()
        src_conn.execute("PRAGMA cache_size=5")
        src_conn.execute("BEGIN IMMEDIATE")
        src_conn.execute("UPDATE markets SET result='no'")
        src_conn.execute("UPDATE marker SET v=1")
        src_conn.execute("UPDATE ballast SET v=REPLACE(v, 'a', 'b')")
        jrn_path = Path(f"{del_db}-journal")
        assert jrn_path.is_file() and jrn_path.stat().st_size > 0
        before_jrn_sha = hashlib.sha256(jrn_path.read_bytes()).hexdigest()
        with ReadOnlyReplayStore(del_db) as ro_del:
            seen_pair = (
                ro_del._conn.execute("SELECT result FROM markets").fetchone()[0],
                ro_del._conn.execute("SELECT v FROM marker").fetchone()[0],
            )
            leaked_b = ro_del._conn.execute("SELECT COUNT(*) FROM ballast WHERE v LIKE 'b%'").fetchone()[0]
            integ = ro_del._conn.execute("PRAGMA integrity_check").fetchone()[0]
        assert seen_pair == ("yes", 0)
        assert leaked_b == 0
        assert integ == "ok"
        assert hashlib.sha256(jrn_path.read_bytes()).hexdigest() == before_jrn_sha
        src_conn.rollback()
    finally:
        src_conn.close()

    # 2) Double-checkpoint A->B->A->B across BOTH copy and source-SHA reads MUST reject matching torn SHA-256!
    wal_db = tmp_path / "double_ckpt.sqlite3"
    st_w = OperationalStore(wal_db)
    tkr = "KXBTC15M-26DEC121200-00"
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    st_w.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    st_w.close()
    wc = sqlite3.connect(wal_db)
    try:
        wc.execute("PRAGMA wal_autocheckpoint=0")
        ins_h = "INSERT INTO data_health_events(session_id,created_at_utc,severity,event_type,source,message,details_json) VALUES(?,?,?,?,?,?,?)"
        wc.executemany(ins_h, [("a", "2026-12-12T19:55:00Z", "info", "pad", "test", "a" * 3000, "{}")] * 640)
        hid = wc.execute(ins_h, ("a", "2026-12-12T19:59:24Z", "warning", "series_metadata_fetch_failed", "kalshi_series", "s", '{"http_status":200}')).lastrowid
        wc.commit()
        wc.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

        def _cur_pair(co: sqlite3.Connection) -> tuple[str, int]:
            return (
                co.execute("SELECT result FROM markets WHERE ticker=?", (tkr,)).fetchone()[0],
                json.loads(co.execute("SELECT details_json FROM data_health_events WHERE id=?", (hid,)).fetchone()[0])["http_status"],
            )

        def _flip() -> None:
            nxt_r, nxt_h = ("no", 503) if _cur_pair(wc) == ("yes", 200) else ("yes", 200)
            wc.execute("UPDATE markets SET result=? WHERE ticker=?", (nxt_r, tkr))
            wc.execute("UPDATE data_health_events SET details_json=? WHERE id=?", (json.dumps({"http_status": nxt_h}), hid))
            wc.commit()
            wc.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

        pts: list[str] = []

        with _snapshot_race(wal_db, _flip, pts):
            ro_dc = ReadOnlyReplayStore(wal_db)
        with ro_dc:
            got_pair = _cur_pair(ro_dc._conn)
        assert len(pts) == 3, f"Expected all 3 race trace points to execute, got {pts}"
        assert got_pair in (("yes", 200), ("no", 503)), f"Accepted torn pair {got_pair}"
    finally:
        wc.close()


def test_r5_scoring_duration_coalesce_legacy_inversion_and_queued_fee(tmp_path: Path) -> None:
    """Prove post-scoring coalesce completion timestamp, legacy inversion counter (kills legacy_inversion), and queued fee ordering."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import ReadOnlyReplayStore, _iter_jsonl_records, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }

    # 1) 20ms scoring duration makes +260ms delta only 240ms after score completion -> BOTH adapter and replay skip & fill 0!
    dur_dir = tmp_path / "score_dur"
    st = OperationalStore(dur_dir / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets([m_row])
    cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
    co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    wr = RawEventWriter(dur_dir / "raw", "a")
    wr.append(
        stream="series_metadata",
        ticker=None,
        payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}},
        received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    co.set_fee_multiplier("1")
    ad = KalshiWebSocketAdapter(cfg, st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
    ad.active_tickers = {tkr}
    now_box = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now_box[0])
    orig_eval = co.evaluate_live_tick

    def _slow_eval(*args: Any, **kwargs: Any) -> dict[str, Any]:
        res = orig_eval(*args, **kwargs)
        if kwargs.get("decision_utc") == (close_dt + timedelta(seconds=-35.8)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"):
            now_box[0] += 0.020
        return res

    co.evaluate_live_tick = _slow_eval  # type: ignore[method-assign]
    vals: list[float] = []
    with patch("kalshi_btc_lab.collectors.ws_adapter.time", clock):
        for idx, sec in enumerate(range(-180, -35)):
            ts_dt = close_dt + timedelta(seconds=sec)
            avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
            w_sz = min(60, len(vals))
            vals.append(46200.0)
            r_dt = ts_dt + timedelta(milliseconds=30)
            now_box[0] = r_dt.timestamp()
            ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
        for off_s, msg_d in [
            (-35.80, {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((close_dt + timedelta(seconds=-35.80)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": []}}),
            (-35.54, {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round((close_dt + timedelta(seconds=-35.54)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "250"}}),
            (-35.24, {"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round((close_dt + timedelta(seconds=-35.24)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}),
        ]:
            dt_f = close_dt + timedelta(seconds=off_s)
            now_box[0] = dt_f.timestamp()
            ad.handle_ws_messages_batch([(json.dumps(msg_d), dt_f.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0")) == 0
    wr.close()
    st.close()
    with ReadOnlyReplayStore(dur_dir / "state" / "kalshi_lab.sqlite3") as ro_dur:
        rep_dur = run_ws_brti_replay_study(store=ro_dur, raw_dir=dur_dir / "raw")
    assert rep_dur["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep_dur["dataset_summary"]["control_equivalence_certified"] is True

    # 2) Legacy cross-stream inversion without adapter_proc_seq MUST increment cross_stream_processing_inversions & withhold cert (kills legacy_inversion!)
    inv_dir = tmp_path / "inv_legacy"
    st_i = OperationalStore(inv_dir / "state" / "kalshi_lab.sqlite3")
    st_i.upsert_markets([m_row])
    wr_i = RawEventWriter(inv_dir / "raw", "a")
    wr_i.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    ad_i = KalshiWebSocketAdapter(cfg, st_i, wr_i, "a", None, lambda: m_row)  # type: ignore[arg-type]
    ad_i.active_tickers = {tkr}
    vals_i: list[float] = []
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals_i[-60:]) / min(60, len(vals_i))) if vals_i else 46200.0
        w_sz = min(60, len(vals_i))
        vals_i.append(46200.0)
        r_dt = ts_dt + timedelta(milliseconds=30)
        ad_i.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    # BRTI at -34.970 written BEFORE queued L2 batch [-35.000 snap, -34.950 delta]
    r_35 = close_dt + timedelta(seconds=-34.97)
    ad_i.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=close_dt + timedelta(seconds=-35), value=46200.0, avg60=46200.0, window_size=60, seq=146)), received_at_utc=r_35.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    t_s = close_dt + timedelta(seconds=-35.0)
    t_d = close_dt + timedelta(seconds=-34.95)
    ad_i.handle_ws_messages_batch(
        [
            (json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_s.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), t_s.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            (json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t_d.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}), t_d.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        ],
        conn_tag="l2",
    )
    wr_i.close()
    st_i.close()
    for p_strip in [
        inv_dir / "raw" / "date=2026-12-12" / "market=_global" / "brti_ws.jsonl",
        inv_dir / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl",
    ]:
        recs_s = list(_iter_jsonl_records(p_strip))
        for r_obj in recs_s:
            r_obj.pop("adapter_proc_seq", None)
            r_obj.pop("adapter_mono_ns", None)
            r_obj.pop("eval_completed_mono_ns", None)
        p_strip.write_text("\n".join(json.dumps(x) for x in recs_s) + "\n", encoding="utf-8")
    with ReadOnlyReplayStore(inv_dir / "state" / "kalshi_lab.sqlite3") as ro_inv:
        rep_inv = run_ws_brti_replay_study(store=ro_inv, raw_dir=inv_dir / "raw")
    assert rep_inv["dataset_summary"]["cross_stream_processing_inversions"] >= 1
    assert "cross_stream_processing_order_inversion" in rep_inv["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert rep_inv["dataset_summary"]["control_equivalence_certified"] is False

    # 3) Queued L2 snapshot (-35.80) dispatched at -35.60 AFTER fee update at -35.70 MUST see updated 2x fee!
    qfee_dir = tmp_path / "queued_fee"
    st_q = OperationalStore(qfee_dir / "state" / "kalshi_lab.sqlite3")
    st_q.upsert_markets([m_row])
    co_q = StrategyCoordinator(store=st_q, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    wr_q = RawEventWriter(qfee_dir / "raw", "a")

    class _FC:
        resp: dict[str, Any] = {}

        async def get_series(self) -> dict[str, Any]:
            return self.resp

    fc_q = _FC()
    pol_q = PublicRestCollector(config=cfg, store=st_q, raw_writer=wr_q, parquet_analytics=None, session_id="a", client=fc_q, coordinator=co_q)  # type: ignore[arg-type]
    fc_q.resp = {"ok": True, "http_status": 200, "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}
    asyncio.run(pol_q.refresh_series_metadata())
    ad_q = KalshiWebSocketAdapter(cfg, st_q, wr_q, "a", co_q, lambda: m_row)  # type: ignore[arg-type]
    ad_q.active_tickers = {tkr}
    vals_q: list[float] = []
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals_q[-60:]) / min(60, len(vals_q))) if vals_q else 46200.0
        w_sz = min(60, len(vals_q))
        vals_q.append(46200.0)
        r_dt = ts_dt + timedelta(milliseconds=30)
        ad_q.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    # Fee 2x arrives at -35.70 BEFORE queued -35.80 L2 snapshot is dispatched at -35.60!
    fc_q.resp = {"ok": True, "http_status": 200, "received_at_utc": (close_dt + timedelta(seconds=-35.70)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}
    asyncio.run(pol_q.refresh_series_metadata())
    t_sq = close_dt + timedelta(seconds=-35.80)
    t_dq = close_dt + timedelta(seconds=-35.50)
    ad_q.handle_ws_messages_batch([(json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_sq.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), t_sq.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    ad_q.handle_ws_messages_batch([(json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t_dq.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}), t_dq.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    co_q.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co_q.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    wr_q.close()
    st_q.close()
    with ReadOnlyReplayStore(qfee_dir / "state" / "kalshi_lab.sqlite3") as ro_qf:
        rep_qf = run_ws_brti_replay_study(store=ro_qf, raw_dir=qfee_dir / "raw")
    assert rep_qf["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.1461


def test_r5_subscription_invalid_bridges_duplicate_live_control_frames_and_batch_degrade(tmp_path: Path) -> None:
    """Prove invalid sibling bridge rejection (kills sibling_validity), live duplicate delta degrade (kills duplicate_live), ok/subscribed, and same-batch sibling gap."""
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"
    cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))

    # 1) Direct live adapter duplicate delta MUST degrade book and return resubscription commands (kills duplicate_live!)
    dup_dir = tmp_path / "dup_live"
    st_d = OperationalStore(dup_dir / "state" / "kalshi_lab.sqlite3")
    wr_d = RawEventWriter(dup_dir / "raw", "a")
    ad_d = KalshiWebSocketAdapter(cfg, st_d, wr_d, "a", None, None)  # type: ignore[arg-type]
    ad_d.active_tickers = {tkr}
    t1 = (close_dt - timedelta(seconds=35)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    t2 = (close_dt - timedelta(seconds=34.7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ad_d.handle_ws_message(json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), received_at_utc=t1, conn_tag="l2")
    assert ad_d.books[tkr].degraded_gap_detected is False
    cmds = ad_d.handle_ws_message(json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 1, "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}), received_at_utc=t2, conn_tag="l2")
    assert ad_d.books[tkr].degraded_gap_detected is True
    assert isinstance(cmds, list) and len(cmds) >= 1
    wr_d.close()
    st_d.close()

    # 2) Invalid sibling frames MUST fail to bridge A1 -> A3 AND withhold certification (kills sibling_validity!)
    sb_dir = tmp_path / "sib_invalid"
    st_s = OperationalStore(sb_dir / "state" / "kalshi_lab.sqlite3")
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }
    st_s.upsert_markets([m_row])
    st_s.close()
    g_dir = sb_dir / "raw" / "date=2026-12-12" / "market=_global"
    g_dir.mkdir(parents=True, exist_ok=True)
    vals: list[float] = []
    b_lines: list[str] = []
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        b_lines.append(_raw_ws_line(session_id="a", received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), monotonic_ns=1000 + idx, ws_message=_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)))
    (g_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")
    (g_dir / "series_metadata.jsonl").write_text(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}) + "\n", encoding="utf-8")
    a_dir = sb_dir / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
    b_dir = sb_dir / "raw" / "date=2026-12-12" / f"market={_safe_segment(other_tkr)}"
    a_dir.mkdir(parents=True, exist_ok=True)
    b_dir.mkdir(parents=True, exist_ok=True)
    ts_a1 = close_dt - timedelta(seconds=35.0)
    ts_b2 = close_dt - timedelta(seconds=34.85)
    ts_a3 = close_dt - timedelta(seconds=34.70)
    (a_dir / "orderbook_ws.jsonl").write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": ts_a1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 5000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts_a1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}})
        + "\n"
        + json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": ts_a3.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 5002, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round(ts_a3.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}})
        + "\n",
        encoding="utf-8",
    )
    for bad_b2 in [
        {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts_b2.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "side": "no", "price_dollars": "1.0", "delta_fp": "5"}},
        {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts_b2.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "side": "no", "price_dollars": "0.50"}},
        {"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts_b2.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["invalid", "10"]], "no_dollars_fp": []}},
        {"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts_b2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.50", "10"]], "no_dollars_fp": []}},
    ]:
        (b_dir / "orderbook_ws.jsonl").write_text(
            json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": ts_b2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 5001, "batch_eval_boundary": True, "ws_message": bad_b2}) + "\n",
            encoding="utf-8",
        )
        with ReadOnlyReplayStore(sb_dir / "state" / "kalshi_lab.sqlite3") as ro_sb:
            rep_sb = run_ws_brti_replay_study(store=ro_sb, raw_dir=sb_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_sb["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_sb["dataset_summary"]["sequence_gap_events"] == 1
        assert rep_sb["dataset_summary"]["control_equivalence_certified"] is False

    # 3) Same-batch [A1_snap, B4_snap] + A5_snap recovery + control ok(seq=2) bridge!
    mb_dir = tmp_path / "same_batch_deg"
    st_m = OperationalStore(mb_dir / "state" / "kalshi_lab.sqlite3")
    st_m.upsert_markets([m_row])
    co_m = StrategyCoordinator(store=st_m, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co_m.set_fee_multiplier("1")
    wr_m = RawEventWriter(mb_dir / "raw", "a")
    wr_m.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    ad_m = KalshiWebSocketAdapter(cfg, st_m, wr_m, "a", co_m, lambda: m_row)  # type: ignore[arg-type]
    ad_m.active_tickers = {tkr}
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        r_dt = ts_dt + timedelta(milliseconds=30)
        ad_m.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    ad_m.handle_ws_messages_batch(
        [
            (json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts_a1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), ts_a1.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            (json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 4, "sending_ts_ms": int(round(ts_b2.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), ts_b2.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        ],
        conn_tag="l2",
    )
    ad_m.handle_ws_messages_batch(
        [
            (json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 5, "sending_ts_ms": int(round(ts_a3.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), ts_a3.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        ],
        conn_tag="l2",
    )
    co_m.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co_m.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert sum(1 for o in co_m.broker.orders.values() if o.filled_qty > Decimal("0")) == 0
    wr_m.close()
    st_m.close()
    with ReadOnlyReplayStore(mb_dir / "state" / "kalshi_lab.sqlite3") as ro_mb:
        rep_mb = run_ws_brti_replay_study(store=ro_mb, raw_dir=mb_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_mb["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep_mb["dataset_summary"]["sequence_gap_events"] == 1


def test_r5_unfinished_batches_heap_4096_malformed_order_and_dashboard_sells(tmp_path: Path) -> None:
    """Prove unfinished-batch detection across EOF & session breaks (kills eof_marker), >4096-record heap damage barrier, and sell UI pills."""
    import subprocess

    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    st = OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    st.close()
    g_dir = tmp_path / "raw" / "date=2026-12-12" / "market=_global"
    ob_dir = tmp_path / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
    g_dir.mkdir(parents=True, exist_ok=True)
    ob_dir.mkdir(parents=True, exist_ok=True)
    vals: list[float] = []
    b_lines: list[str] = []
    for idx, sec in enumerate(range(-180, 0)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        b_lines.append(
            json.dumps(
                {
                    "schema_version": 1,
                    "session_id": "a",
                    "received_at_utc": (ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    "monotonic_ns": 1_000_000 + idx * 1_000_000,
                    "adapter_proc_seq": idx + 1,
                    "adapter_mono_ns": 1_000_000 + idx * 1_000_000,
                    "ws_message": _brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1),
                }
            )
            + "\n"
        )
    (g_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")
    (g_dir / "series_metadata.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"schema_version": 1, "session_id": "b", "received_at_utc": (close_dt - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ts1 = close_dt - timedelta(seconds=35.0)
    ts2 = close_dt - timedelta(seconds=34.7)

    # 1) Unfinished batches: all-False, True-then-False, AND Session A ending False -> Session B ending True MUST all withhold cert (kills eof_marker!)
    for case_rows in [
        [
            {"schema_version": 1, "session_id": "a", "received_at_utc": ts1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 500_000_000, "adapter_proc_seq": 500, "adapter_mono_ns": 500_000_000, "batch_eval_boundary": False, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}},
            {"schema_version": 1, "session_id": "a", "received_at_utc": ts2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 800_000_000, "adapter_proc_seq": 501, "adapter_mono_ns": 800_000_000, "batch_eval_boundary": False, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}},
        ],
        [
            {"schema_version": 1, "session_id": "a", "received_at_utc": ts1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 500_000_000, "adapter_proc_seq": 500, "adapter_mono_ns": 500_000_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}},
            {"schema_version": 1, "session_id": "a", "received_at_utc": ts2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 800_000_000, "adapter_proc_seq": 501, "adapter_mono_ns": 800_000_000, "batch_eval_boundary": False, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(ts2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}},
        ],
        [
            {"schema_version": 1, "session_id": "a", "received_at_utc": ts1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 500_000_000, "adapter_proc_seq": 500, "adapter_mono_ns": 500_000_000, "batch_eval_boundary": False, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}},
            {"schema_version": 1, "session_id": "b", "received_at_utc": ts2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 800_000_000, "adapter_proc_seq": 501, "adapter_mono_ns": 800_000_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(ts2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}},
        ],
    ]:
        (ob_dir / "orderbook_ws.jsonl").write_text("\n".join(json.dumps(r) for r in case_rows) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro_u:
            rep_u = run_ws_brti_replay_study(store=ro_u, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_u["dataset_summary"]["evaluation_scheduling_mode"] == "incomplete_ws_batch_boundaries"
        assert "unverified_batch_boundaries:incomplete_ws_batch_boundaries" in rep_u["dataset_summary"]["control_equivalence_unverified_reasons"]
        assert rep_u["dataset_summary"]["control_equivalence_certified"] is False

    # 2) Paired 4,094 vs 4,096 prefix before executable snapshot + damaged line right AFTER snapshot -> 0 fills on BOTH!
    for prefix_n in (4094, 4096):
        lines_p: list[str] = []
        t0_p = close_dt - timedelta(seconds=80)
        lines_p.append(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t0_p.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t0_p.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": []}}}))
        for j in range(1, prefix_n):
            tj = t0_p + timedelta(milliseconds=j)
            lines_p.append(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": tj.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1 + j, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": j + 1, "sending_ts_ms": int(round(tj.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.9140", "delta_fp": "1"}}}))
        lines_p.append(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": ts1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 9000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": prefix_n + 1, "sending_ts_ms": int(round(ts1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}))
        lines_p.append("malformed-corrupt-line")
        lines_p.append(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": ts2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 9002, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": prefix_n + 2, "sending_ts_ms": int(round(ts2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}}))
        (ob_dir / "orderbook_ws.jsonl").write_text("\n".join(lines_p) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro_h:
            rep_h = run_ws_brti_replay_study(store=ro_h, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_h["arms"]["control_exp004"]["orders_filled"] == 0
        assert rep_h["dataset_summary"]["malformed_ws_book_frames_rejected"] == 1
        assert rep_h["dataset_summary"]["control_equivalence_certified"] is False

    # 3) Dashboard sell transitions: HOLD w/ pending sell -> Exiting YES, HOLD w/ early sale -> Cashed Out YES, EXIT w/ partial 50/50 -> Partial Exit YES
    js_sell = (
        "const fs=require('fs');"
        "const src=fs.readFileSync('src/kalshi_btc_lab/static/dashboard.js','utf8').split('\\nrefresh();')[0];"
        "const fn=new Function(src+'; return explainBotState;')();"
        "const q={harm_stop_triggered:false}; const p={};"
        "const a=fn({ticker:'T',action:'HOLD',side:'yes'},p,q,20,{decision_ticker_state:{ticker:'T',has_open_position:true,has_pending_entry:false,has_pending_exit:true,open_quantity:'100',total_sold_quantity:'0',last_episode_state:'open',last_episode_filled:true,last_episode_exit_reason:null}});"
        "const b=fn({ticker:'T',action:'HOLD',side:'yes'},p,q,20,{decision_ticker_state:{ticker:'T',has_open_position:false,has_pending_entry:false,has_pending_exit:false,open_quantity:'0',total_sold_quantity:'100',last_episode_state:'closed',last_episode_filled:true,last_episode_exit_reason:'fair_value_overpriced_bid_exit'}});"
        "const c=fn({ticker:'T',action:'EXIT',side:'yes'},p,q,20,{decision_ticker_state:{ticker:'T',has_open_position:true,has_pending_entry:false,has_pending_exit:false,open_quantity:'50',total_sold_quantity:'50',last_sell_order_state:'filled_partial_ioc',last_episode_state:'open',last_episode_filled:true,last_episode_exit_reason:null}});"
        "console.log(JSON.stringify([a.pill[0], b.pill[0], c.pill[0]]));"
    )
    sell_out = subprocess.check_output(["node", "-e", js_sell], text=True).strip()
    assert json.loads(sell_out) == ["Exiting YES", "Cashed Out YES", "Partial Exit YES"]


def _build_certified_clocked_single_market(root: Path, *, include_brti: bool = True) -> tuple[Path, Path, datetime, str]:
    """Create a minimal fully clocked, batch-marked, fee-verified 1-market archive that certifies True by default."""
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    db_p = root / "state" / "kalshi_lab.sqlite3"
    raw_p = root / "raw"
    st = OperationalStore(db_p)
    st.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    st.close()
    g_dir = raw_p / "date=2026-12-12" / "market=_global"
    ob_dir = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}"
    g_dir.mkdir(parents=True, exist_ok=True)
    ob_dir.mkdir(parents=True, exist_ok=True)
    (g_dir / "series_metadata.jsonl").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": "a",
                "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "monotonic_ns": 1_000_000,
                "request": {"ok": True, "http_status": 200},
                "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    if include_brti:
        vals: list[float] = []
        b_lines: list[str] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
            w_sz = min(60, len(vals))
            vals.append(46200.0)
            mono_i = 10_000_000 + idx * 1_000_000
            b_lines.append(
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": "a",
                        "received_at_utc": (ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "monotonic_ns": mono_i,
                        "adapter_proc_seq": idx + 1,
                        "adapter_mono_ns": mono_i,
                        "ws_message": _brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1),
                    }
                )
                + "\n"
            )
        (g_dir / "brti_ws.jsonl").write_text("".join(b_lines), encoding="utf-8")
    t1 = close_dt - timedelta(seconds=35.0)
    t2 = close_dt - timedelta(seconds=34.7)
    (ob_dir / "orderbook_ws.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": "a",
                        "received_at_utc": t1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "monotonic_ns": 500_000_000,
                        "adapter_proc_seq": 500,
                        "adapter_mono_ns": 500_000_000,
                        "eval_completed_mono_ns": 500_100_000,
                        "batch_eval_boundary": True,
                        "ws_message": {
                            "type": "orderbook_snapshot",
                            "sid": 1,
                            "seq": 1,
                            "sending_ts_ms": int(round(t1.timestamp() * 1000)),
                            "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]},
                        },
                    }
                ),
                json.dumps(
                    {
                        "schema_version": 1,
                        "session_id": "a",
                        "received_at_utc": t2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "monotonic_ns": 800_000_000,
                        "adapter_proc_seq": 501,
                        "adapter_mono_ns": 800_000_000,
                        "eval_completed_mono_ns": 800_100_000,
                        "batch_eval_boundary": True,
                        "ws_message": {
                            "type": "orderbook_delta",
                            "sid": 1,
                            "seq": 2,
                            "sending_ts_ms": int(round(t2.timestamp() * 1000)),
                            "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"},
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return db_p, raw_p, close_dt, tkr


def test_r6_windows_share_guard_blocks_new_writer_and_preopened_lifetime(tmp_path: Path) -> None:
    """Prove quiescent Windows share guard refuses competing writer (kills share_guard) and pre-opened writer lifetime A->B->A->B rejects torn pairs."""
    from kalshi_btc_lab.ws_replay import ReadOnlyReplayStore

    db_p = tmp_path / "lifetime.sqlite3"
    st = OperationalStore(db_p)
    tkr = "KXBTC15M-26DEC121200-00"
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    st.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    st.close()
    c_setup = sqlite3.connect(db_p)
    c_setup.execute("PRAGMA wal_autocheckpoint=0")
    ins_h = "INSERT INTO data_health_events(session_id,created_at_utc,severity,event_type,source,message,details_json) VALUES(?,?,?,?,?,?,?)"
    c_setup.executemany(ins_h, [("a", "2026-12-12T19:55:00Z", "info", "pad", "test", "a" * 3000, "{}")] * 640)
    hid = c_setup.execute(ins_h, ("a", "2026-12-12T19:59:24Z", "warning", "series_metadata_fetch_failed", "kalshi_series", "s", '{"http_status":200}')).lastrowid
    c_setup.commit()
    c_setup.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    c_setup.close()

    def _pair(co: sqlite3.Connection) -> tuple[str, int]:
        return (
            co.execute("SELECT result FROM markets WHERE ticker=?", (tkr,)).fetchone()[0],
            json.loads(co.execute("SELECT details_json FROM data_health_events WHERE id=?", (hid,)).fetchone()[0])["http_status"],
        )

    # 1) Quiescent Windows share guard MUST block a newly opened rw writer mid-copy (kills share_guard!)
    if os.name == "nt":
        q_ev: list[str] = []

        def try_writer() -> None:
            try:
                with closing(sqlite3.connect(db_p.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.05)) as c_try:
                    c_try.execute("BEGIN IMMEDIATE")
                    c_try.execute("UPDATE markets SET result=result")
                    c_try.rollback()
                    q_ev.append("unblocked")
            except sqlite3.Error:
                q_ev.append("denied")

        copy_file = shutil.copyfile

        def check_guard(src: Path, dst: Path) -> Path:
            if src == db_p.resolve() and not q_ev:
                try_writer()
            return copy_file(src, dst)

        with patch.object(shutil, "copyfile", check_guard):
            with ReadOnlyReplayStore(db_p) as ro_q:
                assert _pair(ro_q._conn) == ("yes", 200)
        assert q_ev == ["denied"]
        # Clean up any 0-byte sidecars left by the denied read-only fallback open so part 2 starts truly sidecar-free
        c_clean = sqlite3.connect(db_p)
        c_clean.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        c_clean.close()
        assert not Path(f"{db_p}-shm").exists() and not Path(f"{db_p}-wal").exists()

    # 2) Pre-opened writer connection with no sidecars at start + close after each checkpoint MUST reach all 3 trace points and NEVER return ('yes', 503)!
    holder: list[sqlite3.Connection | None] = [sqlite3.connect(db_p)]
    log_pts: list[str] = []

    def _change_and_close() -> None:
        w_conn = holder[0]
        assert w_conn is not None
        nxt_r, nxt_h = ("no", 503) if _pair(w_conn) == ("yes", 200) else ("yes", 200)
        w_conn.execute("UPDATE markets SET result=? WHERE ticker=?", (nxt_r, tkr))
        w_conn.execute("UPDATE data_health_events SET details_json=? WHERE id=?", (json.dumps({"http_status": nxt_h}), hid))
        w_conn.commit()
        w_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        w_conn.close()
        holder[0] = None

    def checkpoint() -> None:
        if holder[0] is None:
            holder[0] = sqlite3.connect(db_p)
        _change_and_close()

    try:
        with _snapshot_race(db_p, checkpoint, log_pts):
            ro_lt = ReadOnlyReplayStore(db_p)
    finally:
        if holder[0] is not None:
            holder[0].close()
    with ro_lt:
        accepted = _pair(ro_lt._conn)
    assert len(log_pts) == 3
    assert accepted in (("yes", 200), ("no", 503))


def test_r6_subscription_control_ingest_ack_reset_equal_seq_and_dedup(tmp_path: Path) -> None:
    """Prove ws_subscription control ingestion (kills control_ingest), equal-seq non-deltas, subscribed cursor reset before BRTI, and .gz/plain dedup."""
    import gzip

    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path)
    g_dir = raw_p / "date=2026-12-12" / "market=_global"
    ob_p = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    ctrl_p = g_dir / "ws_subscription.jsonl"
    t1 = close_dt - timedelta(seconds=35.0)
    tc = close_dt - timedelta(seconds=34.85)
    t3 = close_dt - timedelta(seconds=34.7)

    # 1) ok(seq=2) duplicated in .jsonl and .jsonl.gz bridges A1 -> A3 cleanly once (kills control_ingest!)
    ob_p.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 500_000_000, "adapter_proc_seq": 500, "adapter_mono_ns": 500_000_000, "eval_completed_mono_ns": 500_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t3.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 800_000_000, "adapter_proc_seq": 502, "adapter_mono_ns": 800_000_000, "eval_completed_mono_ns": 800_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round(t3.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ok2_line = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": tc.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 650_000_000, "adapter_proc_seq": 501, "adapter_mono_ns": 650_000_000, "ws_message": {"type": "ok", "sid": 1, "seq": 2, "msg": {"channel": "orderbook_delta", "sid": 1}}}) + "\n"
    ctrl_p.write_text(ok2_line, encoding="utf-8")
    (g_dir / "ws_subscription.jsonl.gz").write_bytes(gzip.compress(ok2_line.encode("utf-8")))
    with ReadOnlyReplayStore(db_p) as ro:
        rep_ok2 = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_ok2["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_ok2["dataset_summary"]["sequence_gap_events"] == 0
    assert rep_ok2["dataset_summary"]["control_equivalence_certified"] is True
    (g_dir / "ws_subscription.jsonl.gz").unlink()

    # 2) Equal-sequence ok(seq=1) permits A1 -> ok1 -> A2 without gap; subscribed reset before BRTI preserves book for BRTI!
    ob_p.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=46.1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 140_000_000, "adapter_proc_seq": 135, "adapter_mono_ns": 140_000_000, "eval_completed_mono_ns": 140_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((close_dt - timedelta(seconds=46.1)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=45.69)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 200_000_000, "adapter_proc_seq": 138, "adapter_mono_ns": 200_000_000, "eval_completed_mono_ns": 200_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round((close_dt - timedelta(seconds=45.69)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ctrl_p.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=46.05)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 141_000_000, "adapter_proc_seq": 135, "adapter_mono_ns": 141_000_000, "ws_message": {"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro2:
        rep_rst = run_ws_brti_replay_study(store=ro2, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_rst["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_rst["dataset_summary"]["sequence_gap_events"] == 0

    # 3) Empty control body `{}` counts as malformed frame and withholds certification!
    ctrl_p.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": tc.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 650_000_000, "ws_message": {}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro3:
        rep_badc = run_ws_brti_replay_study(store=ro3, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_badc["dataset_summary"]["malformed_ws_book_frames_rejected"] == 1
    assert rep_badc["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_l2_socket_disconnect_clears_replay_book_without_false_gap(tmp_path: Path) -> None:
    """Prove _run_l2_loop socket disconnect emits _adapter_l2_books_cleared so disconnected BRTI ticks do not submit against cleared books."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors import ws_adapter as wa_mod
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }
    st = OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets([m_row])
    wr = RawEventWriter(tmp_path / "raw", "a")
    wr.append(
        stream="series_metadata",
        ticker=None,
        payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}},
        received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co.set_fee_multiplier("1")
    key_p = tmp_path / "dummy.pem"
    key_p.write_bytes(b"dummy")
    cfg = SimpleNamespace(
        credentials_configured=False,
        balance_precision=Decimal("0.0001"),
        kalshi_private_key_path=key_p,
        kalshi_api_key_id="dummy",
        kalshi_ws_url="wss://api.elections.kalshi.com/trade-api/ws/v2",
    )
    ad = KalshiWebSocketAdapter(cfg, st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
    vals: list[float] = []
    for idx, sec in enumerate(range(-180, -46)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        r_dt = ts_dt + timedelta(milliseconds=30)
        ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")

    stop = asyncio.Event()
    now_off = [-200.0]
    clock_origin = time.monotonic() + 201.0

    class _FakeSock:
        def __init__(self, n: int) -> None:
            self.n = n
            self.i = 0

        async def __aenter__(self) -> _FakeSock:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def send(self, _arg: str) -> None:
            pass

        async def recv(self) -> str:
            self.i += 1
            now_off[0] = -46.10 if self.n == 1 else -45.08
            r_dt = close_dt + timedelta(seconds=now_off[0])
            if self.i == 1:
                return json.dumps({"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 1}})
            if self.i == 2:
                return json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(r_dt.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}})
            if self.n == 1:
                raise ConnectionError("simulated l2 drop")
            await stop.wait()
            raise ConnectionError("done")

    async def _driver() -> None:
        async def _watch() -> None:
            while not ad._last_error:
                await asyncio.sleep(0.005)
            now_off[0] = -45.97
            ts_46 = close_dt + timedelta(seconds=-46)
            r_46 = close_dt + timedelta(seconds=-45.97)
            ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_46, value=46200.0, avg60=46200.0, window_size=60, seq=135)), received_at_utc=r_46.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
            while not ad.books:
                await asyncio.sleep(0.005)
            stop.set()

        with (
            patch.object(wa_mod, "_NoRedirectConnect", side_effect=[_FakeSock(1), _FakeSock(2)]),
            patch.object(wa_mod, "sign_ws_handshake", return_value={}),
            patch.object(wa_mod, "utc_iso", lambda dt=None: (dt or (close_dt + timedelta(seconds=now_off[0]))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            patch.object(wa_mod, "time", SimpleNamespace(monotonic=lambda: now_off[0] + clock_origin)),
            patch("kalshi_btc_lab.storage.utc_iso", lambda dt=None: (dt or (close_dt + timedelta(seconds=now_off[0]))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
        ):
            await asyncio.wait_for(asyncio.gather(ad._run_l2_loop(stop, lambda: tkr), _watch()), timeout=5.0)

    asyncio.run(_driver())
    co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0")) == 0
    wr.close()
    st.close()
    with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep["dataset_summary"]["sequence_gap_events"] == 0
    assert rep["dataset_summary"]["control_equivalence_certified"] is True


def test_r6_pre_gate_coalesce_clock_and_schedule_metadata_integrity(tmp_path: Path) -> None:
    """Prove eval_gate_mono_ns matches pre-gate 40ms delay (+7.673) and stripped/invalid schedule clocks withhold certification."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _iter_jsonl_records, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }
    st = OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets([m_row])
    wr = RawEventWriter(tmp_path / "raw", "a")
    wr.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co.set_fee_multiplier("1")
    cfg = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
    ad = KalshiWebSocketAdapter(cfg, st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
    ad.active_tickers = {tkr}
    vals: list[float] = []
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        avg60 = (sum(vals[-60:]) / min(60, len(vals))) if vals else 46200.0
        w_sz = min(60, len(vals))
        vals.append(46200.0)
        r_dt = ts_dt + timedelta(milliseconds=30)
        ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=avg60, window_size=w_sz, seq=idx + 1)), received_at_utc=r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")

    clock_origin = time.monotonic() + 1.0
    now_v = [clock_origin]
    step_idx = [0]

    evaluate = ad._maybe_evaluate_live

    def _gate_delay(*args: Any, **kwargs: Any) -> Any:
        if step_idx[0] == 1:
            now_v[0] += 0.040
        return evaluate(*args, **kwargs)

    t0 = close_dt + timedelta(seconds=-35.8)
    t1 = close_dt + timedelta(seconds=-35.57)
    t2 = close_dt + timedelta(seconds=-35.27)
    frames = [
        (0.0, t0, {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t0.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": []}}),
        (0.230, t1, {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "250"}}),
        (0.530, t2, {"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round(t2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
    ]
    with patch("kalshi_btc_lab.collectors.ws_adapter.time", SimpleNamespace(monotonic=lambda: now_v[0])):
        for idx_f, (off_s, f_dt, env_f) in enumerate(frames):
            step_idx[0] = idx_f
            now_v[0] = clock_origin + off_s
            with patch.object(ad, "_maybe_evaluate_live", _gate_delay):
                ad.handle_ws_messages_batch([(json.dumps(env_f), f_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0")) == 1
    wr.close()
    st.close()

    with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro:
        rep_ok = run_ws_brti_replay_study(store=ro, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_ok["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_ok["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
    assert rep_ok["dataset_summary"]["control_equivalence_certified"] is True

    ob_file = tmp_path / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    orig_recs = list(_iter_jsonl_records(ob_file))
    for mut_fn in [
        lambda rs: [dict(r, eval_completed_mono_ns=None) for r in rs],
        lambda rs: [dict(r, eval_completed_mono_ns=-1) if i == 0 else r for i, r in enumerate(rs)],
        lambda rs: [dict(r, adapter_mono_ns=0) if i == 1 else r for i, r in enumerate(rs)],
        lambda rs: [{k: v for k, v in r.items() if k != "monotonic_ns"} for r in rs],
    ]:
        mut_rows = [{k: v for k, v in r.items() if v is not None} for r in mut_fn([dict(x) for x in orig_recs])]
        ob_file.write_text("\n".join(json.dumps(r) for r in mut_rows) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro_m:
            rep_m = run_ws_brti_replay_study(store=ro_m, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_m["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_interrupted_batch_flushes_and_repeated_batch_degrade(tmp_path: Path) -> None:
    """Prove failed L2 batches flush staged frames without losing subsequent direct BRTI writes, and repair+gap in one batch emits batch_post_degraded."""
    from types import SimpleNamespace

    import pytest

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _iter_jsonl_records, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"

    # 1) Both JSONDecodeError and KeyError mid-batch reset staging and preserve all subsequent direct BRTI raw records!
    for bad_leaf in ["{", json.dumps({"type": "trade", "sid": 2, "seq": 1, "msg": {"market_ticker": tkr}})]:
        b_dir = tmp_path / f"abort_{abs(hash(bad_leaf))}"
        st_a = OperationalStore(b_dir / "state" / "kalshi_lab.sqlite3")
        wr_a = RawEventWriter(b_dir / "raw", "a")
        ad_a = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False), st_a, wr_a, "a", None, None)  # type: ignore[arg-type]
        ad_a.active_tickers = {tkr}
        t_s1 = close_dt - timedelta(seconds=35.0)
        s1_env = {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_s1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}
        with pytest.raises((json.JSONDecodeError, KeyError)):
            ad_a.handle_ws_messages_batch([(json.dumps(s1_env), t_s1.strftime("%Y-%m-%dT%H:%M:%S.%fZ")), (bad_leaf, (t_s1 + timedelta(milliseconds=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
        assert ad_a._staged_raw_ws_writes is None
        for sec in (-34, -33, -32):
            ts_b = close_dt + timedelta(seconds=sec)
            ad_a.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_b, value=46200.0, avg60=46200.0, window_size=60, seq=190 + sec)), received_at_utc=(ts_b + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
        t_s2 = close_dt - timedelta(seconds=31.9)
        s2_env = {"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t_s2.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}
        ad_a.handle_ws_messages_batch([(json.dumps(s2_env), t_s2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
        wr_a.close()
        st_a.close()
        ob_rows = list(_iter_jsonl_records(b_dir / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"))
        br_rows = list(_iter_jsonl_records(b_dir / "raw" / "date=2026-12-12" / "market=_global" / "brti_ws.jsonl"))
        assert [r["ws_message"]["seq"] for r in ob_rows] == [1, 2]
        assert ob_rows[0]["batch_eval_boundary"] is False
        assert len(br_rows) == 3

    # 2) Prior gap B4, then [A5_snap, B8_snap] in one batch, then A9_snap: A5 carries batch_post_degraded=True and 0 fills match!
    r_dir = tmp_path / "rep_deg"
    m_row = {"ticker": tkr, "status": "finalized", "result": "yes", "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"}
    st_r = OperationalStore(r_dir / "state" / "kalshi_lab.sqlite3")
    st_r.upsert_markets([m_row])
    wr_r = RawEventWriter(r_dir / "raw", "a")
    wr_r.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    co_r = StrategyCoordinator(store=st_r, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co_r.set_fee_multiplier("1")
    ad_r = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001")), st_r, wr_r, "a", co_r, lambda: m_row)  # type: ignore[arg-type]
    ad_r.active_tickers = {tkr}
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        ad_r.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)), received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    for grp in [
        [(-35.8, tkr, 1, [])],
        [(-35.72, other_tkr, 4, [["0.0820", "250"]])],
        [(-35.6, tkr, 5, [["0.0820", "250"]]), (-35.59, other_tkr, 8, [["0.0820", "250"]])],
        [(-35.3, tkr, 9, [["0.0820", "250"]])],
    ]:
        ad_r.handle_ws_messages_batch(
            [
                (
                    json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": sq, "sending_ts_ms": int(round((close_dt + timedelta(seconds=off)).timestamp() * 1000)), "msg": {"market_ticker": tk_i, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": no_lad}}),
                    (close_dt + timedelta(seconds=off)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                )
                for off, tk_i, sq, no_lad in grp
            ],
            conn_tag="l2",
        )
    co_r.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    co_r.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert sum(1 for o in co_r.broker.orders.values() if o.filled_qty > Decimal("0")) == 0
    wr_r.close()
    st_r.close()
    with ReadOnlyReplayStore(r_dir / "state" / "kalshi_lab.sqlite3") as ro_r:
        rep_r = run_ws_brti_replay_study(store=ro_r, raw_dir=r_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_r["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep_r["dataset_summary"]["control_equivalence_certified"] is True


def test_r6_per_market_live_window_brti_and_ws_coverage(tmp_path: Path) -> None:
    """Prove [open_dt, close_dt) per-market BRTI and WS live-window coverage (kills brti_coverage) across single and adjacent markets."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    # 1) Marked, fee-verified book with zero BRTI observations MUST withhold certification solely on missing_brti_observation_coverage (kills brti_coverage!)
    db_nb, raw_nb, close_dt, tkr1 = _build_certified_clocked_single_market(tmp_path / "no_brti", include_brti=False)
    with ReadOnlyReplayStore(db_nb) as ro_nb:
        rep_nb = run_ws_brti_replay_study(store=ro_nb, raw_dir=raw_nb, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_nb["dataset_summary"]["markets_with_brti_coverage"] == 0
    assert rep_nb["dataset_summary"]["markets_missing_brti_coverage_tickers"] == [tkr1]
    assert rep_nb["dataset_summary"]["control_equivalence_unverified_reasons"] == ["missing_brti_observation_coverage"]
    assert rep_nb["dataset_summary"]["control_equivalence_certified"] is False

    # 2) Adjacent markets: Market 1 has BRTI, Market 2 has marked book but zero BRTI in [open_2, close_2) -> cert False on both & second-only!
    db_adj, raw_adj, _, _ = _build_certified_clocked_single_market(tmp_path / "adj", include_brti=True)
    tkr2 = "KXBTC15M-26DEC121215-00"
    close2 = close_dt + timedelta(minutes=15)
    st2 = OperationalStore(db_adj)
    st2.upsert_markets([{"ticker": tkr2, "status": "finalized", "result": "yes", "open_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close2.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"}])
    st2.close()
    ob2 = raw_adj / "date=2026-12-12" / f"market={_safe_segment(tkr2)}" / "orderbook_ws.jsonl"
    ob2.parent.mkdir(parents=True, exist_ok=True)
    t2_s = close2 - timedelta(seconds=35.0)
    ob2.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t2_s.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 900_000_000, "adapter_proc_seq": 900, "adapter_mono_ns": 900_000_000, "eval_completed_mono_ns": 900_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t2_s.timestamp() * 1000)), "msg": {"market_ticker": tkr2, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_adj) as ro_adj:
        rep_both = run_ws_brti_replay_study(store=ro_adj, raw_dir=raw_adj, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        rep_m2 = run_ws_brti_replay_study(store=ro_adj, raw_dir=raw_adj, arms=(DEFAULT_WS_REPLAY_ARMS[0],), since_utc=(close_dt + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert rep_both["dataset_summary"]["markets_with_brti_coverage"] == 1
    assert rep_both["dataset_summary"]["markets_missing_brti_coverage_tickers"] == [tkr2]
    assert rep_both["dataset_summary"]["control_equivalence_certified"] is False
    assert rep_m2["dataset_summary"]["markets_with_brti_coverage"] == 0
    assert rep_m2["dataset_summary"]["control_equivalence_certified"] is False

    # 3) Pre-open-only T-901s snapshot MUST NOT count as live-window WS book coverage!
    pre_dt = close_dt - timedelta(seconds=901)
    (raw_adj / "date=2026-12-12" / f"market={_safe_segment(tkr1)}" / "orderbook_ws.jsonl").write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": pre_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1_000, "adapter_proc_seq": 1, "adapter_mono_ns": 1_000, "eval_completed_mono_ns": 2_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(pre_dt.timestamp() * 1000)), "msg": {"market_ticker": tkr1, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_adj) as ro_pre:
        rep_pre = run_ws_brti_replay_study(store=ro_pre, raw_dir=raw_adj, arms=(DEFAULT_WS_REPLAY_ARMS[0],), until_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert rep_pre["dataset_summary"]["markets_with_ws_books"] == 0
    assert rep_pre["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_non_default_control_execution_parameters_independently_withhold_cert(tmp_path: Path) -> None:
    """Prove each of the 4 non-default execution parameters independently withholds certification (kills control_settings)."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, _, _ = _build_certified_clocked_single_market(tmp_path)
    with ReadOnlyReplayStore(db_p) as ro:
        base = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert base["dataset_summary"]["control_equivalence_certified"] is True
        for override_kw in [
            {"execution_latency_ms": 301},
            {"eval_min_interval_ms": 350},
            {"depth_haircut_fraction": Decimal("0.5")},
            {"balance_precision": Decimal("0.01")},
        ]:
            rep_kw = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],), **override_kw)
            assert rep_kw["dataset_summary"]["control_equivalence_unverified_reasons"] == ["non_default_control_execution_parameters"]
            assert rep_kw["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_control_arm_inclusion_and_duplicate_arm_collision(tmp_path: Path) -> None:
    """Prove omitting control arm or colliding control arm names withholds certification without silent overwrite (kills control_included)."""
    import dataclasses

    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, _, _ = _build_certified_clocked_single_market(tmp_path)
    ctrl_arm = DEFAULT_WS_REPLAY_ARMS[0]
    shadow_arm = dataclasses.replace(ctrl_arm, max_entry_ask=Decimal("0.60"))
    with ReadOnlyReplayStore(db_p) as ro:
        for missing_arms, exp_reasons in [
            ((), ["control_arm_not_included"]),
            (DEFAULT_WS_REPLAY_ARMS[1:], ["control_arm_not_included"]),
            ((shadow_arm,), ["control_arm_not_included", "emitted_control_arm_mismatch"]),
        ]:
            rep_nc = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=missing_arms)
            assert rep_nc["dataset_summary"]["control_equivalence_unverified_reasons"] == exp_reasons
            assert rep_nc["dataset_summary"]["control_equivalence_certified"] is False
        rep_dup1 = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(ctrl_arm, shadow_arm))
        assert list(rep_dup1["arms"].keys()) == ["control_exp004", "control_exp004__duplicate_2"]
        assert rep_dup1["arms"]["control_exp004"]["orders_filled"] == 1
        assert rep_dup1["arms"]["control_exp004__duplicate_2"]["orders_filled"] == 0
        assert rep_dup1["dataset_summary"]["control_equivalence_certified"] is False
        rep_dup2 = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(shadow_arm, ctrl_arm))
        assert rep_dup2["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_strict_series_identity_fee_clocks_damage_and_empty_brti_session(tmp_path: Path) -> None:
    """Prove damaged series rejection (kills series_damage), collector+replay nested KXBTC15M parity, fee clock bounds, and empty BRTI session isolation."""
    import asyncio
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path / "series_dmg")
    s_file = raw_p / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl"

    # 1) Damaged byte in 2x series transition MUST withhold BOTH fee_provenance_verified and control_equivalence_certified (kills series_damage!)
    s_file.write_bytes(
        s_file.read_bytes()
        + b'{"schema_version":1,"session_id":"a","received_at_utc":"2026-12-12T19:59:20Z","monotonic_ns":2000000,"request":{"ok":true,"http_status":200},"data":{"series":{"ticker":"KXBTC15M","fee_multiplier":\xff}}}\n'
    )
    with ReadOnlyReplayStore(db_p) as ro_d:
        rep_d = run_ws_brti_replay_study(store=ro_d, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_d["dataset_summary"]["fee_provenance_verified"] is False
    assert "malformed_series_metadata_records_rejected" in rep_d["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert rep_d["dataset_summary"]["control_equivalence_certified"] is False

    # 2) Flat outer ticker `{"ticker": "KXBTC15M"}`, reverse monotonic clock (`prior UTC, later recorded`), and unclocked transition in clocked session!
    for lines_s, exp_fills, exp_fee_ver, exp_cert in [
        (
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2_000_000, "request": {"ok": False, "http_status": 200}, "data": {"ticker": "KXBTC15M"}}),
            ],
            1,
            True,
            True,
        ),
        (
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=35.1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 900_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}),
            ],
            1,
            True,
            True,
        ),
        (
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ"), "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}),
            ],
            1,
            False,
            False,
        ),
    ]:
        s_file.write_text("\n".join(lines_s) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(db_p) as ro_s:
            rep_s = run_ws_brti_replay_study(store=ro_s, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_s["arms"]["control_exp004"]["orders_filled"] == exp_fills
        if exp_cert:
            assert rep_s["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
        assert rep_s["dataset_summary"]["fee_provenance_verified"] is exp_fee_ver
        assert rep_s["dataset_summary"]["control_equivalence_certified"] is exp_cert

    # 3) PublicRestCollector rejects missing/blank/KXETH15M nested series.ticker on HTTP 200!
    st_p = OperationalStore(tmp_path / "poller_id.sqlite3")
    co_p = StrategyCoordinator(store=st_p, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    wr_p = RawEventWriter(tmp_path / "poller_raw", "a")

    class _StubSeriesClient:
        resp: dict[str, Any] = {}

        async def get_series(self) -> dict[str, Any]:
            return self.resp

    sc = _StubSeriesClient()
    pol = PublicRestCollector(
        config=SimpleNamespace(),  # type: ignore[arg-type]
        store=st_p,
        raw_writer=wr_p,
        parquet_analytics=None,  # type: ignore[arg-type]
        session_id="a",
        client=sc,  # type: ignore[arg-type]
        coordinator=co_p,
    )
    sc.resp = {"ok": True, "http_status": 200, "received_at_utc": "2026-12-12T19:56:00Z", "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}
    asyncio.run(pol.refresh_series_metadata())
    assert co_p.broker.fee_terms_confirmed is True
    for bad_tkr in (None, "", "KXETH15M"):
        s_payload: dict[str, Any] = {"fee_multiplier": "2"}
        if bad_tkr is not None:
            s_payload["ticker"] = bad_tkr
        sc.resp = {"ok": True, "http_status": 200, "received_at_utc": "2026-12-12T19:59:00Z", "data": {"series": s_payload}}
        asyncio.run(pol.refresh_series_metadata())
        assert co_p.broker.fee_terms_confirmed is False
    wr_p.close()
    st_p.close()

    # 4) Empty raw BRTI session_id == "" against active session 'a' book isolates BRTI submission and withholds certification!
    db_es, raw_es, close_es, tkr_es = _build_certified_clocked_single_market(tmp_path / "empty_sess")
    b_es = raw_es / "date=2026-12-12" / "market=_global" / "brti_ws.jsonl"
    b_rows = [json.loads(line) for line in b_es.read_text(encoding="utf-8").splitlines() if line.strip()]
    for r in b_rows:
        if r["received_at_utc"] == (close_es + timedelta(seconds=-46) + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"):
            r["session_id"] = ""
    b_es.write_text("\n".join(json.dumps(r) for r in b_rows) + "\n", encoding="utf-8")
    t461 = close_es - timedelta(seconds=46.1)
    t4569 = close_es - timedelta(seconds=45.69)
    (raw_es / "date=2026-12-12" / f"market={_safe_segment(tkr_es)}" / "orderbook_ws.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t461.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 100_000, "adapter_proc_seq": 134, "adapter_mono_ns": 100_000, "eval_completed_mono_ns": 100_100, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t461.timestamp() * 1000)), "msg": {"market_ticker": tkr_es, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t4569.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 900_000_000, "adapter_proc_seq": 200, "adapter_mono_ns": 900_000_000, "eval_completed_mono_ns": 900_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t4569.timestamp() * 1000)), "msg": {"market_ticker": tkr_es, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_es) as ro_es:
        rep_es = run_ws_brti_replay_study(store=ro_es, raw_dir=raw_es, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_es["arms"]["control_exp004"]["orders_filled"] == 0
    assert "cross_session_book_brti_mismatch" in rep_es["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert rep_es["dataset_summary"]["control_equivalence_certified"] is False


def test_r6_queued_sibling_upper_proc_seq_cross_partition_damage_and_index_perf(tmp_path: Path) -> None:
    """Prove queued sibling upper proc_seq bound (kills sibling_upper), .gz->.jsonl leading damage floor, gapped malformed count, and O(1) control-only index."""
    import gzip

    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _SubscriptionSeqIndex, run_ws_brti_replay_study

    # 1) B4 has earlier UTC than BRTI but was processed later. BRTI submits and A5 fills 100.
    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path / "sib_upper")
    other_tkr = "KXBTC15M-26DEC121145-00"
    ob_a = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    ob_b = raw_p / "date=2026-12-12" / f"market={_safe_segment(other_tkr)}" / "orderbook_ws.jsonl"
    ob_b.parent.mkdir(parents=True, exist_ok=True)
    t_a1 = close_dt - timedelta(seconds=46.1)
    t_b4 = close_dt - timedelta(seconds=45.99)
    t_a5 = close_dt - timedelta(seconds=45.69)
    # Reserve unique processor IDs for A1, B4, A5 between consecutive BRTI receipts.
    brti_file = raw_p / "date=2026-12-12" / "market=_global" / "brti_ws.jsonl"
    brti_rows = _r8_rows(brti_file)
    for i, row in enumerate(brti_rows):
        clock = 10_000_000_000 + i * 1_000_000
        row.update(adapter_proc_seq=10 * (i + 1), monotonic_ns=clock, adapter_mono_ns=clock)
    _r8_write(brti_file, brti_rows)
    ob_a.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_a1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 10_133_500_000, "adapter_proc_seq": 1341, "adapter_mono_ns": 10_133_500_000, "eval_completed_mono_ns": 10_133_600_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_a1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_a5.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 10_134_900_000, "adapter_proc_seq": 1352, "adapter_mono_ns": 10_134_900_000, "eval_completed_mono_ns": 10_134_950_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 5, "sending_ts_ms": int(round(t_a5.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ob_b.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_b4.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 10_134_500_000, "adapter_proc_seq": 1351, "adapter_mono_ns": 10_134_500_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 4, "sending_ts_ms": int(round(t_b4.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro_su:
        rep_su = run_ws_brti_replay_study(store=ro_su, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_su["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep_su["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
    assert rep_su["dataset_summary"]["sequence_gap_events"] == 1
    assert rep_su["dataset_summary"]["control_equivalence_certified"] is True

    # 2) Cross-partition damage: snapshot in .jsonl.gz, bad line FIRST in .jsonl -> 0 fills without repair, 1 fill with repair; gapped malformed delta counts 1!
    db_dm, raw_dm, close_dm, tkr_dm = _build_certified_clocked_single_market(tmp_path / "xpart_dmg")
    ob_plain = raw_dm / "date=2026-12-12" / f"market={_safe_segment(tkr_dm)}" / "orderbook_ws.jsonl"
    ob_gz = ob_plain.with_name("orderbook_ws.jsonl.gz")
    snap_line, delta_line = ob_plain.read_text(encoding="utf-8").splitlines()
    ob_gz.write_bytes(gzip.compress((snap_line + "\n").encode("utf-8")))
    ob_plain.write_text("bad-first-line\n" + delta_line + "\n", encoding="utf-8")
    with ReadOnlyReplayStore(db_dm) as ro_dm:
        rep_fp = run_ws_brti_replay_study(store=ro_dm, raw_dir=raw_dm, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_fp["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep_fp["dataset_summary"]["malformed_ws_book_frames_rejected"] == 1
    assert rep_fp["dataset_summary"]["sequence_gap_events"] == 1
    assert rep_fp["dataset_summary"]["control_equivalence_certified"] is False

    # Gapped seq=4 malformed delta with sibling partition present STILL counts malformed_ws_book_frames_rejected == 1 (never 0, never 2)!
    ob_gz.unlink()
    t_g = close_dm - timedelta(seconds=34.7)
    bad_seq4 = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_g.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 800_000_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 4, "sending_ts_ms": int(round(t_g.timestamp() * 1000)), "msg": {"market_ticker": tkr_dm, "side": "NOT_A_SIDE", "price_dollars": "1.50", "delta_fp": "-5"}}})
    ob_plain.write_text(snap_line + "\n" + bad_seq4 + "\n", encoding="utf-8")
    sib_p = raw_dm / "date=2026-12-12" / f"market={_safe_segment(other_tkr)}" / "orderbook_ws.jsonl"
    sib_p.parent.mkdir(parents=True, exist_ok=True)
    sib_p.write_text(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dm - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 8, "seq": 1, "sending_ts_ms": int(round((close_dm - timedelta(seconds=100)).timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["0.5000", "10"]], "no_dollars_fp": []}}}) + "\n", encoding="utf-8")
    with ReadOnlyReplayStore(db_dm) as ro_g4:
        rep_g4 = run_ws_brti_replay_study(store=ro_g4, raw_dir=raw_dm, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_g4["dataset_summary"]["malformed_ws_book_frames_rejected"] == 1
    assert rep_g4["dataset_summary"]["sequence_gap_events"] == 1
    assert rep_g4["dataset_summary"]["control_equivalence_certified"] is False

    # 3) Single-market day with ws_subscription.jsonl does NOT index exclude_ticker's own L2 frames!
    sib_p.unlink()
    sib_p.parent.rmdir()
    (raw_dm / "date=2026-12-12" / "market=_global" / "ws_subscription.jsonl").write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dm - timedelta(seconds=50)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 5000, "ws_message": {"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}}) + "\n",
        encoding="utf-8",
    )
    idx_perf = _SubscriptionSeqIndex(raw_dm)
    idx_perf._ensure_window_loaded(("date=2026-12-12",), exclude_ticker=tkr_dm)
    assert len(idx_perf._seq_map) == 0
    assert sum(len(v) for v in idx_perf._stream_events.values()) == 1


def test_r7_short_shm_refusal_and_cleanup(tmp_path: Path) -> None:
    """Refuse <136-byte -shm sidecars without mutating source files or leaking temp snapshot dirs (kills short_shm)."""
    import hashlib
    import sqlite3
    import tempfile

    import pytest

    from kalshi_btc_lab.ws_replay import ReadOnlyReplayStore

    for sz in (0, 1, 135):
        case_dir = tmp_path / f"shm_{sz}"
        db_p, _, _, _ = _build_certified_clocked_single_market(case_dir)
        shm_p = Path(f"{db_p}-shm")
        shm_p.write_bytes(b"\x00" * sz)
        before_hashes = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in db_p.parent.iterdir()}
        snap_before = {p.name for p in Path(tempfile.gettempdir()).glob("kbl_ro_snap_*")}
        with pytest.raises(sqlite3.DatabaseError):
            ReadOnlyReplayStore(db_p)
        after_hashes = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in db_p.parent.iterdir()}
        snap_after = {p.name for p in Path(tempfile.gettempdir()).glob("kbl_ro_snap_*")}
        assert after_hashes == before_hashes
        assert snap_after - snap_before == set()


def test_r7_residual_empty_journal_on_wal_prevents_hybrid_snapshot(tmp_path: Path) -> None:
    """Reject torn YES/503 hybrid snapshot on pre-opened Windows WAL race even when an empty -journal sidecar exists."""

    from kalshi_btc_lab import ws_replay as wr_mod
    from kalshi_btc_lab.ws_replay import ReadOnlyReplayStore

    db_p = tmp_path / "wal_jrn.sqlite3"
    st = OperationalStore(db_p)
    tkr = "KXBTC15M-26DEC121200-00"
    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    st.upsert_markets(
        [
            {
                "ticker": tkr,
                "status": "finalized",
                "result": "yes",
                "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "strike_type": "greater_or_equal",
                "floor_strike_text": "46000.00",
                "expiration_value_text": "46200.00",
                "fee_multiplier": "1",
            }
        ]
    )
    st.close()
    c_setup = sqlite3.connect(db_p)
    c_setup.execute("PRAGMA wal_autocheckpoint=0")
    ins_h = "INSERT INTO data_health_events(session_id,created_at_utc,severity,event_type,source,message,details_json) VALUES(?,?,?,?,?,?,?)"
    c_setup.executemany(ins_h, [("a", "2026-12-12T19:55:00Z", "info", "pad", "test", "a" * 3000, "{}")] * 640)
    hid = c_setup.execute(
        ins_h,
        ("a", "2026-12-12T19:59:24Z", "warning", "series_metadata_fetch_failed", "kalshi_series", "s", '{"http_status":200,"_recorded_monotonic_ns":1000}'),
    ).lastrowid
    c_setup.commit()
    c_setup.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    c_setup.close()

    # Place residual empty -journal beside the checkpointed WAL database
    Path(f"{db_p}-journal").touch()

    def _pair(co: sqlite3.Connection) -> tuple[str, int]:
        return (
            co.execute("SELECT result FROM markets WHERE ticker=?", (tkr,)).fetchone()[0],
            json.loads(co.execute("SELECT details_json FROM data_health_events WHERE id=?", (hid,)).fetchone()[0])["http_status"],
        )

    if os.name != "nt" and hasattr(os, "fork"):
        import fcntl

        with wr_mod._acquire_sqlite_shared_read_lock(db_p):
            wr_mod._read_sqlite_file_stamp(db_p, Path(f"{db_p}-wal"), Path(f"{db_p}-shm"))
            pid = os.fork()
            if pid == 0:
                fh_c = db_p.open("r+b")
                try:
                    fcntl.lockf(fh_c.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000064)
                except OSError:
                    os._exit(1)
                os._exit(0)
            _, st_w = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(st_w) == 1
        return

    holder: list[sqlite3.Connection | None] = [sqlite3.connect(db_p)]
    log_pts: list[str] = []

    def _change_and_close() -> None:
        w_conn = holder[0]
        assert w_conn is not None
        nxt_r, nxt_h = ("no", 503) if _pair(w_conn) == ("yes", 200) else ("yes", 200)
        w_conn.execute("UPDATE markets SET result=? WHERE ticker=?", (nxt_r, tkr))
        w_conn.execute(
            "UPDATE data_health_events SET details_json=? WHERE id=?",
            (json.dumps({"http_status": nxt_h, "_recorded_monotonic_ns": 1000}), hid),
        )
        w_conn.commit()
        w_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        w_conn.close()
        holder[0] = None

    def checkpoint() -> None:
        if holder[0] is None:
            holder[0] = sqlite3.connect(db_p)
        _change_and_close()

    try:
        with _snapshot_race(db_p, checkpoint, log_pts):
            ro_j = ReadOnlyReplayStore(db_p)
    finally:
        if holder[0] is not None:
            holder[0].close()
    with ro_j:
        accepted = _pair(ro_j._conn)
    assert len(log_pts) == 3
    assert accepted in (("yes", 200), ("no", 503))


def test_r7_inactive_ticker_outside_active_tickers_skips_scoring(tmp_path: Path) -> None:
    """Drive an executable book outside active_tickers and require 0 submissions and inactive raw evidence (kills inactive)."""
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _iter_jsonl_records, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }
    st = OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets([m_row])
    wr = RawEventWriter(tmp_path / "raw", "a")
    wr.append(
        stream="series_metadata",
        ticker=None,
        payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}},
        received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co.set_fee_multiplier("1")
    ad = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001")), st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
    ad.active_tickers = {other_tkr}
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        ad.handle_ws_message(
            json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)),
            received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            conn_tag="brti",
        )
    for idx_s, off_s in enumerate((-35.8, -35.5), 1):
        t_s = close_dt + timedelta(seconds=off_s)
        env_s = {
            "type": "orderbook_snapshot",
            "sid": 1,
            "seq": idx_s,
            "sending_ts_ms": int(round(t_s.timestamp() * 1000)),
            "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]},
        }
        ad.handle_ws_messages_batch([(json.dumps(env_s), t_s.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    wr.close()
    st.close()

    ob_recs = list(_iter_jsonl_records(tmp_path / "raw" / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"))
    assert [(r.get("ticker_active"), r.get("eval_outcome")) for r in ob_recs] == [(False, "inactive_ticker"), (False, "inactive_ticker")]
    with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["arms"]["control_exp004"]["orders_submitted"] == 0
    assert rep["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep["dataset_summary"]["markets_with_ws_books"] == 0
    assert rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_recorded_inactive_market_and_eval_exception_parity(tmp_path: Path) -> None:
    """Match intact adapter recordings for inactive_market and eval_exception across both L2 and forced BRTI evaluations."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"
    m_row = {
        "ticker": tkr,
        "status": "finalized",
        "result": "yes",
        "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "strike_type": "greater_or_equal",
        "floor_strike_text": "46000.00",
        "expiration_value_text": "46200.00",
        "fee_multiplier": "1",
    }
    other_row = dict(m_row, ticker=other_tkr)

    for case_id, l2_offs, exp_sub, exp_fill, exp_cert in [
        ("other_market", (-35.8, -35.5), 0, 0, True),
        ("meta_lag", (-35.8, -35.5), 1, 0, True),
        ("first_throw", (-35.8, -35.5), 1, 0, False),
        ("inactive_at_tick", (-46.1, -45.69), 1, 0, True),
        ("forced_throw", (-46.1, -45.69), 1, 0, False),
    ]:
        c_dir = tmp_path / case_id
        st = OperationalStore(c_dir / "state" / "kalshi_lab.sqlite3")
        st.upsert_markets([m_row])
        wr = RawEventWriter(c_dir / "raw", "a")
        wr.append(
            stream="series_metadata",
            ticker=None,
            payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}},
            received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        co.set_fee_multiplier("1")
        cur_dt_box: list[datetime | None] = [None]

        def _active_cb() -> dict[str, Any] | None:
            if case_id == "other_market":
                return other_row
            if case_id == "meta_lag" and cur_dt_box[0] == close_dt + timedelta(seconds=-35.8):
                return None
            if case_id == "inactive_at_tick" and cur_dt_box[0] == close_dt + timedelta(seconds=-45.97):
                return None
            return m_row

        ad = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001")), st, wr, "a", co, _active_cb)  # type: ignore[arg-type]
        ad.active_tickers = {tkr}
        orig_eval = co.evaluate_live_tick

        def _score_wrap(*args: Any, **kwargs: Any) -> Any:
            if case_id == "first_throw" and cur_dt_box[0] == close_dt + timedelta(seconds=-35.8):
                raise ValueError("synthetic L2 eval error")
            if case_id == "forced_throw" and cur_dt_box[0] == close_dt + timedelta(seconds=-45.97):
                raise ValueError("synthetic BRTI eval error")
            return orig_eval(*args, **kwargs)

        events: list[tuple[datetime, bool, str, str]] = []
        for idx, sec in enumerate(range(-180, 0)):
            ts_dt = close_dt + timedelta(seconds=sec)
            r_dt = ts_dt + timedelta(milliseconds=30)
            events.append((r_dt, True, json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)), r_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")))
        for sq, off_v in enumerate(l2_offs, 1):
            l_dt = close_dt + timedelta(seconds=off_v)
            l_env = {"type": "orderbook_snapshot", "sid": 1, "seq": sq, "sending_ts_ms": int(round(l_dt.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}
            events.append((l_dt, False, json.dumps(l_env), l_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")))
        events.sort(key=lambda item: item[0])

        with patch.object(co, "evaluate_live_tick", _score_wrap):
            for ev_dt, is_b, raw_j, r_utc in events:
                cur_dt_box[0] = ev_dt
                if is_b:
                    ad.handle_ws_message(raw_j, received_at_utc=r_utc, conn_tag="brti")
                else:
                    ad.handle_ws_messages_batch([(raw_j, r_utc)], conn_tag="l2")
        co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        wr.close()
        st.close()

        assert len(co.broker.orders) == exp_sub
        assert sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0")) == exp_fill
        with ReadOnlyReplayStore(c_dir / "state" / "kalshi_lab.sqlite3") as ro:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=c_dir / "raw")
        assert rep["arms"]["control_exp004"]["orders_submitted"] == exp_sub
        assert rep["arms"]["control_exp004"]["orders_filled"] == exp_fill
        assert rep["dataset_summary"]["control_equivalence_certified"] is exp_cert
        if not exp_cert:
            assert "recorded_adapter_eval_exceptions" in rep["dataset_summary"]["control_equivalence_unverified_reasons"]


def test_r7_contradictory_recorded_eval_fee_terms_withholds_both_flags(tmp_path: Path) -> None:
    """Contradict recorded eval_fee_confirmed or eval_fee_multiplier and inspect both verification flags (kills eval_terms)."""
    from kalshi_btc_lab.cli import main as cli_main
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path / "terms")
    ob_p = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    base_rows = [json.loads(ln) for ln in ob_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for idx_r, row_r in enumerate(base_rows):
        row_r.update(
            eval_schema_version=2,
            ticker_active=True,
            eval_gate_mono_ns=row_r["adapter_mono_ns"],
            eval_outcome="evaluated" if idx_r == 0 else "coalesced_skip",
        )
        if idx_r == 0:
            row_r["eval_fee_confirmed"] = True
            row_r["eval_fee_multiplier"] = "1"
        else:
            row_r.pop("eval_completed_mono_ns", None)

    for bad_k, bad_v, exp_reason in [
        ("eval_fee_confirmed", False, "contradictory_recorded_eval_fee_terms"),
        ("eval_fee_multiplier", "3.0", "contradictory_recorded_eval_fee_terms"),
        ("eval_fee_multiplier", "oops", "malformed_eval_schedule_metadata"),
    ]:
        mut_rows = [dict(r) for r in base_rows]
        mut_rows[0][bad_k] = bad_v
        ob_p.write_text("\n".join(json.dumps(r) for r in mut_rows) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(db_p) as ro:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep["dataset_summary"]["fee_provenance_verified"] is False
        assert rep["dataset_summary"]["control_equivalence_certified"] is False
        assert exp_reason in rep["dataset_summary"]["control_equivalence_unverified_reasons"]

    # CLI boundary on non-numeric eval_fee_multiplier="oops" must NOT escape with unhandled ValueError!
    out_json = tmp_path / "out_oops.json"
    rc = cli_main(["ws-replay", "--data-dir", str(tmp_path / "terms"), "--output", str(out_json)])
    assert rc == 0
    cli_rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert cli_rep["dataset_summary"]["fee_provenance_verified"] is False
    assert cli_rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_sole_brti_receipt_exactly_at_open_satisfies_coverage(tmp_path: Path) -> None:
    """Require [open_dt, close_dt) BRTI coverage when sole BRTI receipt arrives exactly at open_dt (kills open_interval)."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, _ = _build_certified_clocked_single_market(tmp_path / "exact_open", include_brti=False)
    open_dt = close_dt - timedelta(minutes=15)
    b_p = raw_p / "date=2026-12-12" / "market=_global" / "brti_ws.jsonl"
    b_p.parent.mkdir(parents=True, exist_ok=True)
    b_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": "a",
                "received_at_utc": open_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "monotonic_ns": 5_000,
                "adapter_proc_seq": 1,
                "adapter_mono_ns": 5_000,
                "ws_message": _brti_ws_envelope(ts_dt=open_dt, value=46200.0, avg60=46200.0, window_size=60, seq=1),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["dataset_summary"]["markets_with_brti_coverage"] == 1
    assert rep["dataset_summary"]["markets_missing_brti_coverage_tickers"] == []


def test_r7_identical_deltas_distinct_proc_seq_without_writer_clocks(tmp_path: Path) -> None:
    """Retain two identical deltas with distinct processing IDs when writer clocks are removed (kills proc_identity)."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path / "dup_pseq")
    ob_p = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    t0 = close_dt - timedelta(seconds=35.0)
    t_dup = close_dt - timedelta(seconds=34.95)
    t_fill = close_dt - timedelta(seconds=34.70)
    dup_env = {
        "type": "orderbook_delta",
        "sid": 1,
        "seq": 2,
        "sending_ts_ms": int(round(t_dup.timestamp() * 1000)),
        "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"},
    }
    ob_p.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t0.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "adapter_proc_seq": 146, "adapter_mono_ns": 100_000, "eval_completed_mono_ns": 100_100, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t0.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"], ["0.5000", "50"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_dup.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "adapter_proc_seq": 148, "adapter_mono_ns": 150_000, "batch_eval_boundary": True, "ws_message": dup_env}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_dup.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "adapter_proc_seq": 149, "adapter_mono_ns": 151_000, "sid_seq_rejected": True, "batch_eval_boundary": True, "ws_message": dup_env}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_fill.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "adapter_proc_seq": 150, "adapter_mono_ns": 400_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_delta", "sid": 1, "seq": 3, "sending_ts_ms": int(round(t_fill.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "yes", "price_dollars": "0.5000", "delta_fp": "5"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["dataset_summary"]["sequence_gap_events"] == 1
    assert rep["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_recorded_sid_rejection_without_subscribed_control_withholds_cert(tmp_path: Path) -> None:
    """Delete only the subscribed reset from a recorded rejected delta and require 0 fills + missing_subscription_control_evidence (kills recorded_reject)."""
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    m_row = {"ticker": tkr, "status": "finalized", "result": "yes", "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"}
    st = OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")
    st.upsert_markets([m_row])
    wr = RawEventWriter(tmp_path / "raw", "a")
    wr.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
    co.set_fee_multiplier("1")
    ad = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001")), st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
    ad.active_tickers = {tkr}
    for idx, sec in enumerate(range(-180, -35)):
        ts_dt = close_dt + timedelta(seconds=sec)
        ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)), received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
    t1, t2, t3 = close_dt - timedelta(seconds=35.8), close_dt - timedelta(seconds=35.7), close_dt - timedelta(seconds=35.5)
    ad.handle_ws_messages_batch([(json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}), t1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    ad.handle_ws_messages_batch([(json.dumps({"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}), t2.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    ad.handle_ws_messages_batch([(json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": int(round(t3.timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}), t3.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
    wr.close()
    st.close()

    (tmp_path / "raw" / "date=2026-12-12" / "market=_global" / "ws_subscription.jsonl").write_bytes(b"")
    with ReadOnlyReplayStore(tmp_path / "state" / "kalshi_lab.sqlite3") as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=tmp_path / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep["dataset_summary"]["sequence_gap_events"] == 1
    assert "missing_subscription_control_evidence" in rep["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_queued_sibling_missing_only_proc_seq_uses_writer_clock(tmp_path: Path) -> None:
    """Remove only the queued sibling adapter_proc_seq and require the earlier fill + incomplete_cross_stream_proc_seq (kills sibling_writer)."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, tkr = _build_certified_clocked_single_market(tmp_path / "sib_writer")
    other_tkr = "KXBTC15M-26DEC121145-00"
    ob_a = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    ob_b = raw_p / "date=2026-12-12" / f"market={_safe_segment(other_tkr)}" / "orderbook_ws.jsonl"
    ob_b.parent.mkdir(parents=True, exist_ok=True)
    t_a1 = close_dt - timedelta(seconds=46.1)
    t_b4 = close_dt - timedelta(seconds=45.99)
    t_a5 = close_dt - timedelta(seconds=45.69)
    # BRTI tick at sec=-46 has received_at_utc = -45.97s, adapter_proc_seq = 135, and monotonic_ns = 1_350_000_000!
    ob_a.write_text(
        "\n".join(
            [
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_a1.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1_345_000_000, "adapter_proc_seq": 134, "adapter_mono_ns": 1_345_000_000, "eval_completed_mono_ns": 1_345_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": int(round(t_a1.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
                json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_a5.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1_358_000_000, "adapter_proc_seq": 137, "adapter_mono_ns": 1_358_000_000, "eval_completed_mono_ns": 1_358_100_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 5, "sending_ts_ms": int(round(t_a5.timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Remove adapter_proc_seq from B4 while keeping writer monotonic_ns > BRTI's 1_350_000_000 (1_355_000_000 > 1_350_000_000)!
    ob_b.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": t_b4.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 1_355_000_000, "batch_eval_boundary": True, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 4, "sending_ts_ms": int(round(t_b4.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro:
        rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep["arms"]["control_exp004"]["orders_filled"] == 1
    assert rep["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
    assert "incomplete_cross_stream_proc_seq" in rep["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_series_request_boolean_and_status_validation_parity(tmp_path: Path) -> None:
    """Reject non-boolean ok ('false'/503, 1/200) and contradictory status shapes in both collector and replay (kills verified_request)."""
    import asyncio
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _SeriesFeeTimeline, run_ws_brti_replay_study

    class _StubClient:
        resp: dict[str, Any] = {}

        async def get_series(self) -> dict[str, Any]:
            return self.resp

    for idx_c, (ok_val, st_val, exp_conf, exp_rate, exp_bad) in enumerate(
        [
            (True, 200, True, Decimal("2"), 0),
            ("false", 503, False, Decimal("1"), 1),
            (1, 200, False, Decimal("1"), 1),
            (True, 503, False, Decimal("1"), 1),
            (True, None, False, Decimal("1"), 1),
            (False, 503, True, Decimal("1"), 0),
        ]
    ):
        p_dir = tmp_path / f"poll_{idx_c}"
        st = OperationalStore(p_dir / "state" / "kalshi_lab.sqlite3")
        wr = RawEventWriter(p_dir / "raw", "a")
        co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        cl = _StubClient()
        pol = PublicRestCollector(
            config=SimpleNamespace(),  # type: ignore[arg-type]
            store=st,
            raw_writer=wr,
            parquet_analytics=None,  # type: ignore[arg-type]
            session_id="a",
            client=cl,  # type: ignore[arg-type]
            coordinator=co,
        )
        cl.resp = {"ok": True, "http_status": 200, "received_at_utc": "2026-12-12T19:56:00Z", "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}
        asyncio.run(pol.refresh_series_metadata())
        cl.resp = {"ok": ok_val, "http_status": st_val, "received_at_utc": "2026-12-12T19:59:24Z", "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}
        asyncio.run(pol.refresh_series_metadata())
        wr.close()
        st.close()
        assert co.broker.fee_terms_confirmed is exp_conf
        assert co.broker.fee_multiplier == exp_rate
        tl = _SeriesFeeTimeline(raw_dir=p_dir / "raw", store=None)
        assert tl.malformed_series_records == exp_bad
        _, r_mult, _, _ = tl.resolve_at_detailed(datetime(2026, 12, 12, 19, 59, 25, tzinfo=timezone.utc), {"fee_multiplier": "1"}, session_id="a", monotonic_ns=10**20)
        assert r_mult == exp_rate

    # Also test missing ok / missing http_status / null request directly on replay archive
    db_p, raw_p, close_dt, _ = _build_certified_clocked_single_market(tmp_path / "req_raw")
    s_file = raw_p / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl"
    base_1x = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}})
    for bad_req in [{"ok": "false", "http_status": 503}, {"http_status": 503}, {"ok": True}, None, {}]:
        bad_2x = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=36)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2_000, "request": bad_req, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}})
        s_file.write_text(base_1x + "\n" + bad_2x + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(db_p) as ro:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
        assert rep["dataset_summary"]["fee_provenance_verified"] is False
        assert rep["dataset_summary"]["control_equivalence_certified"] is False


def test_r7_unclocked_fee_transitions_and_monotonic_transition_order(tmp_path: Path) -> None:
    """Withhold verification on sole unclocked fee transition and order clocked transitions by monotonic_ns regardless of UTC/file order."""
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, _ = _build_certified_clocked_single_market(tmp_path / "fee_ord")
    s_file = raw_p / "date=2026-12-12" / "market=_global" / "series_metadata.jsonl"

    # 1) Sole unclocked 2x transition on a clocked decision MUST withhold BOTH fee_provenance_verified and control_equivalence_certified
    s_file.write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=36)).strftime("%Y-%m-%dT%H:%M:%SZ"), "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}}) + "\n",
        encoding="utf-8",
    )
    with ReadOnlyReplayStore(db_p) as ro1:
        rep_unc = run_ws_brti_replay_study(store=ro1, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_unc["dataset_summary"]["fee_provenance_verified"] is False
    assert rep_unc["dataset_summary"]["control_equivalence_certified"] is False
    assert "unverified_fee_transition_clocks" in rep_unc["dataset_summary"]["control_equivalence_unverified_reasons"]

    # 2) 2x has later UTC (-36s) but earlier monotonic_ns (1_000_000), while 1x has earlier UTC (-39s) and later monotonic_ns (2_000_000) -> 1x wins in BOTH file orders!
    rec_1x = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=39)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 2_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}})
    rec_2x = json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_dt - timedelta(seconds=36)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 1_000_000, "request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}})
    for order_pair in [(rec_1x, rec_2x), (rec_2x, rec_1x)]:
        s_file.write_text("\n".join(order_pair) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(db_p) as ro2:
            rep_ord = run_ws_brti_replay_study(store=ro2, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_ord["arms"]["control_exp004"]["total_net_pnl_usd"] == 7.673
        assert rep_ord["dataset_summary"]["fee_provenance_verified"] is True
        assert rep_ord["dataset_summary"]["control_equivalence_certified"] is True


def test_r7_subscription_reset_with_differing_sequence_origins_and_deleted_ack_or_clear(tmp_path: Path) -> None:
    """Match adapter across (1,1)/(5,1)/(1,5)/(5,5) post-reset sequence origins, deleted acks/clears, interrupted batches, and -1/0/+1ms close caps."""
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.coordinator import FAIR_VALUE_SETTLEMENT_POLICY, StrategyCoordinator
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    close_dt = datetime(2026, 12, 12, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC121200-00"
    other_tkr = "KXBTC15M-26DEC121145-00"
    m_row = {"ticker": tkr, "status": "finalized", "result": "yes", "open_time": (close_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"), "close_time": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "strike_type": "greater_or_equal", "floor_strike_text": "46000.00", "expiration_value_text": "46200.00", "fee_multiplier": "1"}

    for old_q, new_q, exp_fills, exp_gaps in [(1, 1, 1, 0), (5, 1, 0, 1), (1, 5, 1, 0), (5, 5, 1, 0)]:
        r_dir = tmp_path / f"reset_{old_q}_{new_q}"
        st = OperationalStore(r_dir / "state" / "kalshi_lab.sqlite3")
        st.upsert_markets([m_row])
        wr = RawEventWriter(r_dir / "raw", "a")
        wr.append(stream="series_metadata", ticker=None, payload={"request": {"ok": True, "http_status": 200}, "data": {"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}}, received_at_utc=(close_dt - timedelta(seconds=200)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        co = StrategyCoordinator(store=st, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        co.set_fee_multiplier("1")
        ad = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001")), st, wr, "a", co, lambda: m_row)  # type: ignore[arg-type]
        ad.active_tickers = {tkr}
        for idx, sec in enumerate(range(-180, -35)):
            ts_dt = close_dt + timedelta(seconds=sec)
            ad.handle_ws_message(json.dumps(_brti_ws_envelope(ts_dt=ts_dt, value=46200.0, avg60=46200.0, window_size=min(60, idx + 1), seq=idx + 1)), received_at_utc=(ts_dt + timedelta(milliseconds=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), conn_tag="brti")
        for off_s, env_f in [
            (-35.8, {"type": "orderbook_snapshot", "sid": 1, "seq": old_q, "sending_ts_ms": int(round((close_dt - timedelta(seconds=35.8)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}),
            (-35.7, {"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}),
            (-35.61, {"type": "ok", "sid": 1, "seq": new_q}),
            (-35.5, {"type": "orderbook_delta", "sid": 1, "seq": new_q + 1, "sending_ts_ms": int(round((close_dt - timedelta(seconds=35.5)).timestamp() * 1000)), "msg": {"market_ticker": tkr, "side": "no", "price_dollars": "0.0820", "delta_fp": "-5"}}),
        ]:
            f_dt = close_dt + timedelta(seconds=off_s)
            ad.handle_ws_messages_batch([(json.dumps(env_f), f_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))], conn_tag="l2")
        co.expire_stale_orders(close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        co.settle_market(tkr, outcome_yes=True, settled_at_utc=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        wr.close()
        st.close()
        assert sum(1 for o in co.broker.orders.values() if o.filled_qty > Decimal("0")) == exp_fills
        with ReadOnlyReplayStore(r_dir / "state" / "kalshi_lab.sqlite3") as ro:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=r_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep["arms"]["control_exp004"]["orders_filled"] == exp_fills
        assert rep["dataset_summary"]["sequence_gap_events"] == exp_gaps
        assert rep["dataset_summary"]["control_equivalence_certified"] is True

        if (old_q, new_q) == (1, 5):
            # Deleting ws_subscription.jsonl on (1, 5) MUST withhold certification!
            (r_dir / "raw" / "date=2026-12-12" / "market=_global" / "ws_subscription.jsonl").write_bytes(b"")
            with ReadOnlyReplayStore(r_dir / "state" / "kalshi_lab.sqlite3") as ro_lost:
                rep_lost = run_ws_brti_replay_study(store=ro_lost, raw_dir=r_dir / "raw", arms=(DEFAULT_WS_REPLAY_ARMS[0],))
            assert rep_lost["dataset_summary"]["control_equivalence_certified"] is False
            assert "missing_subscription_control_evidence" in rep_lost["dataset_summary"]["control_equivalence_unverified_reasons"]

    # Direct -1ms / 0ms / +1ms close sibling cap assertions: 1, 0, 0 gaps and exact-close certification preserved (kills close_cap!)
    for off_ms, exp_g in [(-0.001, 1), (0.0, 0), (0.001, 0)]:
        db_c, raw_c, c_dt, _ = _build_certified_clocked_single_market(tmp_path / f"cap_{off_ms}")
        sib_dt = c_dt + timedelta(seconds=off_ms)
        sib_f = raw_c / sib_dt.strftime("date=%Y-%m-%d") / f"market={_safe_segment(other_tkr)}" / "orderbook_ws.jsonl"
        sib_f.parent.mkdir(parents=True, exist_ok=True)
        sib_f.write_text(json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": sib_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "monotonic_ns": 9_999_000_000, "adapter_proc_seq": 999, "ws_message": {"type": "orderbook_snapshot", "sid": 1, "seq": 9, "sending_ts_ms": int(round(sib_dt.timestamp() * 1000)), "msg": {"market_ticker": other_tkr, "yes_dollars_fp": [["0.9140", "250"]], "no_dollars_fp": [["0.0820", "250"]]}}}) + "\n", encoding="utf-8")
        with ReadOnlyReplayStore(db_c) as ro_c:
            rep_c = run_ws_brti_replay_study(store=ro_c, raw_dir=raw_c, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
        assert rep_c["dataset_summary"]["sequence_gap_events"] == exp_g
        assert rep_c["dataset_summary"]["control_equivalence_certified"] is True


def test_r7_duplicate_arm_key_reservation_and_empty_market_parity(tmp_path: Path) -> None:
    """Reserve all supplied arm names so generated __duplicate_<n> suffixes never overwrite supplied names on normal or empty runs."""
    import dataclasses

    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    db_p, raw_p, close_dt, _ = _build_certified_clocked_single_market(tmp_path / "arms_dup")
    c = DEFAULT_WS_REPLAY_ARMS[0]
    alt = dataclasses.replace(c, max_entry_ask=Decimal("0.60"))
    named = dataclasses.replace(c, name=f"{c.name}__duplicate_2")
    with ReadOnlyReplayStore(db_p) as ro:
        for seq_arms in [(c, alt, named), (c, named, alt), (named, c, alt)]:
            rep = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=seq_arms)
            assert len(rep["arms"]) == 3
            assert sorted(v["orders_filled"] for v in rep["arms"].values()) == [0, 1, 1]
            assert rep["dataset_summary"]["control_equivalence_certified"] is False
            rep_empty = run_ws_brti_replay_study(
                store=ro,
                raw_dir=raw_p,
                arms=seq_arms,
                since_utc=(close_dt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            assert len(rep_empty["arms"]) == 3


def test_r7_cumulative_damage_floor_across_empty_partitions_and_study_self_index_exclusion(tmp_path: Path) -> None:
    """Propagate valid timestamp floor across empty intervening partitions and verify run_ws_brti_replay_study indexes 0 self-ticker rows."""
    import gzip
    from unittest.mock import patch

    from kalshi_btc_lab import ws_replay as wr_mod
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, _SubscriptionSeqIndex, run_ws_brti_replay_study

    # 1) Empty intervening partition between .jsonl.gz snapshot and damaged .jsonl continuation MUST keep 0 fills!
    db_p, raw_p, _, tkr = _build_certified_clocked_single_market(tmp_path / "empty_mid")
    ob_plain = raw_p / "date=2026-12-12" / f"market={_safe_segment(tkr)}" / "orderbook_ws.jsonl"
    snap_ln, delta_ln = ob_plain.read_text(encoding="utf-8").splitlines()
    ob_plain.with_name("orderbook_ws.jsonl.gz").write_bytes(gzip.compress((snap_ln + "\n").encode("utf-8")))
    ob_plain.with_name("orderbook_ws.jsonl.part2.jsonl.gz").write_bytes(gzip.compress(b""))
    ob_plain.write_text("corrupt-line\n" + delta_ln + "\n", encoding="utf-8")
    with ReadOnlyReplayStore(db_p) as ro:
        rep_em = run_ws_brti_replay_study(store=ro, raw_dir=raw_p, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_em["arms"]["control_exp004"]["orders_filled"] == 0
    assert rep_em["dataset_summary"]["malformed_ws_book_frames_rejected"] == 1
    assert rep_em["dataset_summary"]["control_equivalence_certified"] is False

    # 2) Full run_ws_brti_replay_study (which calls has_intervening_disconnect_clear first!) MUST index 0 self-ticker L2 rows!
    db_i, raw_i, close_i, tkr_i = _build_certified_clocked_single_market(tmp_path / "self_excl")
    (raw_i / "date=2026-12-12" / "market=_global" / "ws_subscription.jsonl").write_text(
        json.dumps({"schema_version": 1, "session_id": "a", "received_at_utc": (close_i - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%SZ"), "monotonic_ns": 200_000_000, "adapter_mono_ns": 200_000_000, "adapter_proc_seq": 181, "ws_message": {"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta", "sid": 1}}}) + "\n",
        encoding="utf-8",
    )
    created_indices: list[_SubscriptionSeqIndex] = []
    orig_cls = _SubscriptionSeqIndex

    def _capture_idx(*args: Any, **kwargs: Any) -> _SubscriptionSeqIndex:
        inst = orig_cls(*args, **kwargs)
        created_indices.append(inst)
        return inst

    with patch.object(wr_mod, "_SubscriptionSeqIndex", _capture_idx), ReadOnlyReplayStore(db_i) as ro_i:
        rep_i = run_ws_brti_replay_study(store=ro_i, raw_dir=raw_i, arms=(DEFAULT_WS_REPLAY_ARMS[0],))
    assert rep_i["dataset_summary"]["control_equivalence_certified"] is True
    assert len(created_indices) == 1
    assert sum(len(v) for k, v in created_indices[0]._stream_events.items() if k[3] == tkr_i) == 0


@pytest.mark.parametrize("mode", ["PERSIST", "TRUNCATE"])
def test_r8_zeroed_journal_excludes_writer_during_snapshot(tmp_path: Path, mode: str) -> None:
    from kalshi_btc_lab import ws_replay

    db = tmp_path / "guard.db"
    journal = Path(f"{db}-journal")
    with closing(sqlite3.connect(db, timeout=0)) as writer:
        writer.execute(f"PRAGMA journal_mode={mode}")
        writer.execute("CREATE TABLE marker(v)")
        writer.execute("INSERT INTO marker VALUES (1)")
        writer.commit()
        if mode == "PERSIST":
            assert journal.stat().st_size >= 512 and journal.read_bytes()[:8] == bytes(8)
        else:
            assert journal.stat().st_size == 0

        copy = shutil.copyfile
        commits = []

        def try_commit(src: Path, dst: Path) -> Path:
            if src == db.resolve():
                try:
                    writer.execute("UPDATE marker SET v=2")
                    writer.commit()
                    commits.append(True)
                except sqlite3.OperationalError:
                    writer.rollback()
                    commits.append(False)
            return copy(src, dst)

        with patch.object(shutil, "copyfile", try_commit), ws_replay.ReadOnlyReplayStore(db) as snapshot:
            assert commits == [False]
            assert snapshot._conn.execute("SELECT v FROM marker").fetchone()[0] == 1


def test_r8_persist_to_wal_reprobes_before_copy(tmp_path: Path) -> None:
    from kalshi_btc_lab import ws_replay

    db = tmp_path / "transition.db"
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA journal_mode=PERSIST")
        writer.execute("CREATE TABLE marker(v)")
    assert db.read_bytes()[18:20] == b"\x01\x01"
    guard = ws_replay._hold_readonly_share_guard_if_quiescent
    modes = []
    sidecars = []

    @contextmanager
    def switch_before_guard(path: Path, *, has_sidecars: bool) -> Iterator[None]:
        modes.append(path.read_bytes()[18:20])
        sidecars.append(has_sidecars)
        if len(modes) == 1:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            writer.execute("INSERT INTO marker VALUES (42)")
            writer.commit()
            assert Path(f"{db}-wal").stat().st_size > 0
        with guard(path, has_sidecars=has_sidecars):
            yield

    with closing(sqlite3.connect(db)) as writer, patch.object(
        ws_replay, "_hold_readonly_share_guard_if_quiescent", switch_before_guard
    ):
        with ws_replay.ReadOnlyReplayStore(db) as snapshot:
            assert snapshot._conn.execute("SELECT v FROM marker").fetchone()[0] == 42
    assert modes == [b"\x01\x01", b"\x02\x02"]
    assert sidecars == [False, True]


@pytest.mark.parametrize("header", [bytes(8), b"badmagic"])
def test_r8_non_hot_journal_never_bypasses_lock(tmp_path: Path, header: bytes) -> None:
    from kalshi_btc_lab import ws_replay

    db = tmp_path / "locked.db"
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("CREATE TABLE marker(v)")
        Path(f"{db}-journal").write_bytes(header + bytes(504))
        with patch.object(ws_replay, "_acquire_sqlite_shared_read_lock", side_effect=BlockingIOError("busy")), \
                patch.object(ws_replay.time, "sleep"), pytest.raises(sqlite3.DatabaseError, match="busy"):
            with ws_replay.ReadOnlyReplayStore(db):
                pytest.fail("accepted an unlocked rollback snapshot")


@pytest.mark.parametrize("payload", [[], {"series": {"ticker": "KXBTC15M"}}, {"series": "unavailable"}])
def test_r8_transient_series_errors_preserve_monotonic_order(tmp_path: Path, payload: Any) -> None:
    from kalshi_btc_lab.ws_replay import _SeriesFeeTimeline

    directory = tmp_path / "date=2026-12-12" / "market=_global"
    directory.mkdir(parents=True)
    decision = datetime(2026, 12, 12, 20, tzinfo=timezone.utc)

    def record(seconds: int, **fields: Any) -> dict:
        return dict(session_id="a", received_at_utc=(decision + timedelta(seconds=seconds)).isoformat(), **fields)

    records = [
        record(-3, monotonic_ns=200, request=dict(ok=True, http_status=200),
               data={"series": {"ticker": "KXBTC15M", "fee_multiplier": "1"}}),
        record(-2, request=dict(ok=False, http_status=503), data=payload),
        record(-1, monotonic_ns=100, request=dict(ok=True, http_status=200),
               data={"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}),
    ]
    path = directory / "series_metadata.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    timeline = _SeriesFeeTimeline(raw_dir=tmp_path, store=None)
    assert timeline.malformed_series_records == 0
    assert [event[4] for event in timeline._events] == ["confirm", "transient_err", "confirm"]
    assert timeline.resolve_at_full(decision, {}, session_id="a", monotonic_ns=300) == (
        True, Decimal("1"), True, False, False
    )
    records.append(record(0, request=dict(ok=False, http_status=200), data=[]))
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    timeline = _SeriesFeeTimeline(raw_dir=tmp_path, store=None)
    confirmed, _, _, tie, unclocked = timeline.resolve_at_full(decision, {}, session_id="a", monotonic_ns=300)
    assert not confirmed and tie and unclocked


def test_r8_poller_records_transient_payload_without_invalidating_fee(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
    from kalshi_btc_lab.storage import RawEventWriter
    from kalshi_btc_lab.ws_replay import _SeriesFeeTimeline

    client = Mock()
    client.get_series = AsyncMock(side_effect=[
        dict(ok=True, http_status=200, received_at_utc="2026-12-12T19:59:00Z",
             data={"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}),
        dict(ok=False, http_status=503, received_at_utc="2026-12-12T19:59:01Z", data=[]),
    ])
    with closing(OperationalStore(tmp_path / "poll.db")) as store, closing(RawEventWriter(tmp_path, "a")) as writer:
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        poller = PublicRestCollector(config=Mock(), store=store, raw_writer=writer, parquet_analytics=Mock(),
                                     session_id="a", client=client, coordinator=coord)
        asyncio.run(poller.refresh_series_metadata())
        asyncio.run(poller.refresh_series_metadata())
        assert coord.broker.fee_terms_confirmed and coord.broker.fee_multiplier == 2
    timeline = _SeriesFeeTimeline(raw_dir=tmp_path, store=None)
    assert [event[4] for event in timeline._events] == ["confirm", "transient_err"]
    assert timeline.malformed_series_records == 0
    assert timeline.resolve_at_full(datetime(2026, 12, 12, 20, tzinfo=timezone.utc), {},
                                    session_id="a", monotonic_ns=10**20) == (True, Decimal("2"), True, False, False)


def _r8_replay(root: Path) -> dict:
    from kalshi_btc_lab.ws_replay import DEFAULT_WS_REPLAY_ARMS, ReadOnlyReplayStore, run_ws_brti_replay_study

    with ReadOnlyReplayStore(root / "state" / "kalshi_lab.sqlite3") as store:
        return run_ws_brti_replay_study(store=store, raw_dir=root / "raw", arms=DEFAULT_WS_REPLAY_ARMS[:1])


def _r8_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _r8_write(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@contextmanager
def _r8_live(root: Path) -> Iterator[tuple[Any, Any, list[tuple[str, str]], list[tuple[str, str]]]]:
    """Run an actual paper coordinator with the same warmup, snapshot and arrival in each case."""
    from types import SimpleNamespace

    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter
    from kalshi_btc_lab.storage import RawEventWriter

    db, raw, _, ticker = _build_certified_clocked_single_market(root)
    day = raw / "date=2026-12-12"

    def frames(path: Path) -> list[tuple[str, str]]:
        result = [(json.dumps(r["ws_message"]), r["received_at_utc"]) for r in _r8_rows(path)]
        path.unlink()
        return result

    ticks = frames(day / "market=_global" / "brti_ws.jsonl")
    books = frames(day / f"market={ticker}" / "orderbook_ws.jsonl")
    with closing(OperationalStore(db)) as store, closing(RawEventWriter(raw, "a")) as writer:
        market = store.get_market(ticker)
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY,
                                    require_confirmed_fee_multiplier=True)
        coord.set_fee_multiplier("1")
        config = SimpleNamespace(credentials_configured=False, balance_precision=Decimal("0.0001"))
        adapter = KalshiWebSocketAdapter(config, store, writer, "a", coord, lambda: market)
        adapter.active_tickers = {ticker}
        for text, receipt in ticks[:145]:
            adapter.handle_ws_message(text, received_at_utc=receipt, conn_tag="brti")
        yield adapter, coord, books, ticks[145:]


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("outcome", ["inactive_market", "eval_exception"])
def test_r8_pending_order_fills_before_scoring(tmp_path: Path, batched: bool, outcome: str) -> None:
    with _r8_live(tmp_path) as (adapter, coordinator, books, _):
        def send(frame: tuple[str, str]) -> None:
            if batched:
                adapter.handle_ws_messages_batch([frame], conn_tag="l2")
            else:
                adapter.handle_ws_message(frame[0], received_at_utc=frame[1], conn_tag="l2")

        send(books[0])
        assert coordinator.broker.has_active_orders
        fail = (patch.object(adapter, "get_active_market_meta", return_value=None) if outcome == "inactive_market"
                else patch.object(coordinator, "evaluate_live_tick", side_effect=ValueError("synthetic failure")))
        if outcome == "eval_exception":
            # A fresh snapshot always reaches scoring, even inside the coalescing window.
            snapshot = dict(json.loads(books[0][0]), seq=2)
            books[1] = (json.dumps(snapshot), books[1][1])
        with fail:
            send(books[1])
        assert sum(order.filled_qty > 0 for order in coordinator.broker.orders.values()) == 1
    book_rows = _r8_rows(next(tmp_path.glob("raw/date=*/market=*/orderbook_ws.jsonl")))
    assert book_rows[-1]["eval_outcome"] == outcome
    result = _r8_replay(tmp_path)
    assert result["arms"]["control_exp004"]["orders_filled"] == 1
    assert result["dataset_summary"]["control_equivalence_certified"] is (outcome == "inactive_market")


def test_r8_brti_batch_scores_only_at_final_tick(tmp_path: Path) -> None:
    from kalshi_btc_lab import ws_replay

    with _r8_live(tmp_path) as (adapter, coordinator, books, ticks):
        adapter.handle_ws_messages_batch(books[:1], conn_tag="l2")
        with patch.object(coordinator, "evaluate_live_tick", wraps=coordinator.evaluate_live_tick) as live:
            adapter.handle_ws_messages_batch(ticks[:2], conn_tag="brti")
        assert [c.kwargs["decision_utc"] for c in live.call_args_list] == [ticks[1][1]]
    before, boundary = _r8_rows(next(tmp_path.glob("raw/date=*/market=*/brti_ws.jsonl")))[-2:]
    assert before["batch_eval_boundary"] is False and before["brti_eval_decisions"] == {}
    assert "eval_completed_mono_ns" not in before
    assert boundary["batch_eval_boundary"] is True
    assert next(iter(boundary["brti_eval_decisions"].values()))["outcome"] == "evaluated"
    with patch.object(ws_replay, "_evaluate_single_slot_tick", wraps=ws_replay._evaluate_single_slot_tick) as replay:
        result = _r8_replay(tmp_path)
    assert {c.kwargs["decision_utc"] for c in replay.call_args_list} == {books[0][1], ticks[1][1]}
    assert result["dataset_summary"]["control_equivalence_certified"] is True


@pytest.mark.parametrize("kind", ["orderbook_snapshot", "orderbook_delta"])
def test_r8_non_dict_l2_body_counts_as_malformed(tmp_path: Path, kind: str) -> None:
    _build_certified_clocked_single_market(tmp_path)
    path = next(tmp_path.glob("raw/date=*/market=*/orderbook_ws.jsonl"))
    rows = _r8_rows(path)
    next(r for r in rows if r["ws_message"]["type"] == kind)["ws_message"]["msg"] = ["x"]
    _r8_write(path, rows)
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert summary["malformed_ws_book_frames_rejected"] == 1
    assert not summary["control_equivalence_certified"]


@pytest.mark.parametrize(("case", "expected"), [
    ("matching", (46200.0, 46200.0)), ("index", None), ("channel", None), ("raw", None),
    ("stored_value", None), ("stored_avg", None), ("source", None), ("missing", None),
    ("different_value", (46199.0, 46200.0)), ("different_average", (46200.0, 46199.0)),
])
def test_r8_prior_session_hydrates_only_validated_sqlite_values(tmp_path: Path, case: str, expected: Any) -> None:
    from types import SimpleNamespace

    from kalshi_btc_lab import ws_replay
    from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter, parse_cfbenchmarks_value_message
    from kalshi_btc_lab.storage import RawEventWriter

    _, ticks, _, _ = _r8_schema2(tmp_path)
    rows = _r8_rows(ticks)
    prior = rows[130]
    prior["session_id"] = "prior"
    _r8_write(ticks, rows)
    envelope = prior["ws_message"]
    source = json.loads(envelope["msg"]["data"])
    target = source["time"]
    if case == "different_value":
        envelope["msg"]["data"] = json.dumps(dict(source, value=46199))
    if case == "different_average":
        envelope["msg"]["avg_60s_data"]["value"] = "46199"
    stored = parse_cfbenchmarks_value_message(envelope, received_at_utc=prior["received_at_utc"])
    stored.update({
        "index": {"index_id": "OTHER"}, "channel": {"channel": "trade"}, "raw": {"raw_json": "invalid-json"},
        "stored_value": {"value": "46198"}, "stored_avg": {"avg_60s_value": "46198"},
        "source": {"source_ts_ms": target - 1}, "matching": {"value": "46200.0000", "avg_60s_value": "46200"},
    }.get(case, {}))
    close = "2026-12-12T20:00:00Z"

    def tick_value(ring: BrtiRingBuffer) -> tuple[float, float | None] | None:
        return next(((t.value, t.avg_60s_value) for t in ring.causal_ticks_as_of(close) if t.source_ts_ms == target), None)

    db = tmp_path / "state" / "kalshi_lab.sqlite3"
    with closing(OperationalStore(db)) as store, closing(RawEventWriter(tmp_path / "startup", "a")) as writer:
        if case != "missing":
            store.insert_brti_observation(stored)
        adapter = KalshiWebSocketAdapter(SimpleNamespace(credentials_configured=False), store, writer, "a")
        startup_tick = tick_value(adapter.brti_ring)

    observed = []
    score = ws_replay.compute_settlement_fair_value

    def capture_score(**kwargs: Any) -> dict:
        if kwargs["decision_utc"] == "2026-12-12T19:59:25.000000Z":
            observed.append(tick_value(kwargs["ring"]))
        return score(**kwargs)

    with patch.object(ws_replay, "compute_settlement_fair_value", capture_score):
        summary = _r8_replay(tmp_path)["dataset_summary"]
    reasons = summary["control_equivalence_unverified_reasons"]
    assert ("cross_session_book_brti_mismatch" in reasons) is (case != "matching")
    assert summary["control_equivalence_certified"] is (case == "matching")
    assert startup_tick == expected
    assert observed == [startup_tick]


def test_r8_foreign_tick_excluded_after_book_even_with_sqlite_row(tmp_path: Path) -> None:
    from kalshi_btc_lab import ws_replay
    from kalshi_btc_lab.collectors.ws_adapter import parse_cfbenchmarks_value_message

    _, ticks, _, _ = _r8_schema2(tmp_path)
    rows = _r8_rows(ticks)
    foreign = rows[-1]
    foreign["session_id"] = "foreign"
    _r8_write(ticks, rows)
    parsed = parse_cfbenchmarks_value_message(foreign["ws_message"], received_at_utc=foreign["received_at_utc"])
    with closing(OperationalStore(tmp_path / "state" / "kalshi_lab.sqlite3")) as store:
        store.insert_brti_observation(parsed)
    with patch.object(ws_replay, "_evaluate_single_slot_tick", wraps=ws_replay._evaluate_single_slot_tick) as score:
        summary = _r8_replay(tmp_path)["dataset_summary"]
    assert "cross_session_book_brti_mismatch" in summary["control_equivalence_unverified_reasons"]
    assert not summary["control_equivalence_certified"]
    assert foreign["received_at_utc"] not in {c.kwargs["decision_utc"] for c in score.call_args_list}
    assert summary["final_60s_missing_brti_slots"] == 35


def test_r8_other_control_channels_do_not_anchor_l2(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import _SubscriptionSeqIndex

    day = tmp_path / "date=2026-12-12"
    directory = day / "market=_global"
    directory.mkdir(parents=True)
    rows = [dict(session_id="a", received_at_utc="2026-12-12T19:59:25Z", monotonic_ns=n, adapter_proc_seq=n,
                 adapter_mono_ns=n, ws_message=dict(type=kind, sid=1, seq=n, msg=dict(channel="trade")))
            for n, kind in enumerate(("subscribed", "ok", "unsubscribed"), 1)]
    _r8_write(directory / "ws_subscription.jsonl", rows)
    counters = {}
    index = _SubscriptionSeqIndex(tmp_path, diag_counters=counters)
    index._ensure_window_loaded((day.name,))
    assert not index._stream_events and not counters.get("malformed_ob_frames")


def test_r8_bounded_index_scans_and_logarithmic_lookups(tmp_path: Path) -> None:
    from kalshi_btc_lab.ws_replay import _SubscriptionSeqIndex

    day = tmp_path / "date=2026-12-12"
    directory = day / "market=_global"
    directory.mkdir(parents=True)
    for n in range(20):
        (day / f"market=KXBTC15M-{n}").mkdir()
    start = datetime(2026, 12, 12, 19, tzinfo=timezone.utc)

    def pos(n: int) -> tuple[datetime, int, int]:
        return start + timedelta(milliseconds=n), n, n

    rows = []
    for n in range(1, 4097):
        msg = (dict(type="_adapter_l2_books_cleared", reason="disconnect", l2_clear_gen=n)
               if n % 2 == 0 else dict(type="ok", sid=1, seq=n, msg={}))
        rows.append(dict(session_id="a", received_at_utc=pos(n)[0].isoformat(), monotonic_ns=n,
                         adapter_proc_seq=n, adapter_mono_ns=n, ws_message=msg))
    _r8_write(directory / "ws_subscription.jsonl", rows)
    index = _SubscriptionSeqIndex(tmp_path)
    listings = []
    iterdir = Path.iterdir

    def counted(path: Path) -> Iterator[Path]:
        if path == day:
            listings.append(path)
        return iterdir(path)

    with patch.object(Path, "iterdir", counted):
        for _ in range(30):
            index._ensure_window_loaded((day.name,), exclude_ticker="KXBTC15M-0")
        index._ensure_window_loaded((day.name,), exclude_ticker="KXBTC15M-1")
    assert "KXBTC15M-0" in index._loaded_market_partitions[day.name]
    assert listings == [day]

    class CountedEvents(list):
        reads = 0

        def __getitem__(self, key: Any) -> Any:
            self.reads += 1
            return super().__getitem__(key)

        def __iter__(self) -> Iterator:
            for i in range(len(self)):
                yield self[i]

    dc_key = (day.name, "a")
    ctrl_key = (day.name, "a", 1, "_control")
    disconnects = CountedEvents(index._disconnect_by_proc[dc_key])
    by_time = CountedEvents(index._disconnect_events[dc_key])
    controls = CountedEvents(index._stream_events[ctrl_key])
    index._disconnect_by_proc[dc_key] = disconnects
    index._disconnect_events[dc_key] = by_time
    index._stream_events[ctrl_key] = controls
    assert index.has_intervening_disconnect_clear(session_id="a", prev_pos=pos(4093), cur_pos=pos(4094)) == pos(4094)[0]
    assert index.has_intervening_disconnect_clear(session_id="a", prev_pos=pos(4094), cur_pos=pos(4095)) is None
    assert index.has_intervening_disconnect_clear(
        session_id="a", prev_pos=(pos(4093)[0], 0, 0), cur_pos=(pos(4095)[0], 0, 0)
    ) == pos(4094)[0]
    events = index._collect_bounded_sibling_events(session_id="a", sid=1, exclude_ticker="",
                                                   min_pos=pos(4093), max_dt=pos(4095)[0],
                                                   max_mono_ns=4095, max_proc_seq=4095)
    assert [event[3] for event in events] == [4095]
    assert 0 < disconnects.reads < 40 and 0 < by_time.reads < 20 and 0 < controls.reads < 20


@pytest.mark.parametrize("kind", ["ok", "unsubscribed", "list_subscriptions"])
def test_r8_deleted_control_before_delta_snapshot_batch(tmp_path: Path, kind: str) -> None:
    with _r8_live(tmp_path) as (adapter, coordinator, books, _):
        adapter.handle_ws_messages_batch(books[:1], conn_tag="l2")
        ack = dict(type=kind, sid=1, seq=2, msg={})
        delta = dict(json.loads(books[1][0]), seq=3)
        snapshot = dict(json.loads(books[0][0]), seq=4)
        adapter.handle_ws_messages_batch([
            (json.dumps(ack), "2026-12-12T19:59:25.100000Z"),
            (json.dumps(delta), books[1][1]),
            (json.dumps(snapshot), "2026-12-12T19:59:25.400000Z"),
        ], conn_tag="l2")
        assert sum(order.filled_qty > 0 for order in coordinator.broker.orders.values()) == 1
    assert _r8_replay(tmp_path)["dataset_summary"]["control_equivalence_certified"]
    next(tmp_path.glob("raw/date=*/market=*/ws_subscription.jsonl")).unlink()
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert "missing_subscription_control_evidence" in summary["control_equivalence_unverified_reasons"]
    assert not summary["control_equivalence_certified"]


def _r8_schema2(root: Path) -> tuple[Path, Path, Path, str]:
    """Clocked, valid schema-2 frames with room between the book and tick for controls."""
    _, raw, _, ticker = _build_certified_clocked_single_market(root)
    day = raw / "date=2026-12-12"
    books = day / f"market={ticker}" / "orderbook_ws.jsonl"
    ticks = day / "market=_global" / "brti_ws.jsonl"
    controls = ticks.with_name("ws_subscription.jsonl")
    order_rows = _r8_rows(books)
    for n, row in enumerate(order_rows, 1):
        row.update(eval_schema_version=2, l2_clear_gen=0, l2_batch_id=n, ticker_active=True,
                   adapter_proc_seq=n * 500, eval_gate_mono_ns=row["adapter_mono_ns"],
                   eval_outcome="evaluated", eval_fee_confirmed=True, eval_fee_multiplier="1",
                   batch_post_degraded=False)
    _r8_write(books, order_rows)
    tick_rows = _r8_rows(ticks)[:146]
    for row in tick_rows:
        row.update(eval_schema_version=2, l2_clear_gen=0, brti_eval_decisions={}, batch_eval_boundary=True)
    tick_rows[-1].update(adapter_proc_seq=700, adapter_mono_ns=600_000_000, monotonic_ns=600_000_000,
                         eval_completed_mono_ns=600_000_030, brti_eval_decisions={
                             ticker: dict(outcome="evaluated", gate_ns=600_000_010, completed_ns=600_000_020,
                                          fee_confirmed=True, fee_multiplier="1")
                         })
    _r8_write(ticks, tick_rows)
    _r8_write(controls, [dict(session_id="a", received_at_utc="2026-12-12T19:59:25.010000Z",
                              adapter_proc_seq=600, monotonic_ns=550_000_000, adapter_mono_ns=550_000_000,
                              ws_message=dict(type="ok", sid=1, seq=1, msg={}))])
    return books, ticks, controls, ticker


def test_r8_schema2_intact_control(tmp_path: Path) -> None:
    _r8_schema2(tmp_path)
    result = _r8_replay(tmp_path)
    assert result["dataset_summary"]["control_equivalence_unverified_reasons"] == []
    assert result["dataset_summary"]["control_equivalence_certified"]


@pytest.mark.parametrize(("stream", "field", "bad"), [
    ("book", "l2_clear_gen", None), ("brti", "l2_clear_gen", None), ("brti", "l2_clear_gen", False),
    ("book", "l2_batch_id", None), ("book", "l2_batch_id", 0), ("book", "l2_batch_id", 1),
    ("brti", "brti_eval_decisions", None), ("brti", "brti_eval_decisions", []),
    ("brti", "batch_eval_boundary", False), ("brti", "batch_eval_boundary", 1),
    ("decision", "outcome", "sid_seq_rejected"), ("decision", "gate_ns", 599_999_999),
    ("decision", "completed_ns", 600_000_009), ("decision", "completed_ns", 600_000_031),
    ("other", "outcome", "sid_seq_rejected"), ("other", "completed_ns", 600_000_031),
    ("other", "gate_ns", None),
])
def test_r8_schema2_requires_complete_consistent_schedule(tmp_path: Path, stream: str, field: str, bad: Any) -> None:
    books, ticks, _, ticker = _r8_schema2(tmp_path)
    path = books if stream == "book" else ticks
    rows = _r8_rows(path)
    record = rows[-1]
    if stream in ("decision", "other"):
        entries = record["brti_eval_decisions"]
        record = entries[ticker] if stream == "decision" else entries.setdefault("other", dict(entries[ticker]))
    if bad is None:
        record.pop(field)
    else:
        record[field] = bad
    _r8_write(path, rows)
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert not summary["control_equivalence_certified"]
    assert {"contradictory_eval_schedule_metadata", "malformed_eval_schedule_metadata"}.intersection(
        summary["control_equivalence_unverified_reasons"]
    )


@pytest.mark.parametrize(("stream", "field", "value"), [
    ("control", "adapter_proc_seq", 500), ("control", "adapter_proc_seq", 700),
    ("control", "adapter_mono_ns", 600_000_001), ("control", "monotonic_ns", 499_999_999),
    ("brti", "adapter_proc_seq", 500), ("brti", "adapter_mono_ns", 499_999_999),
    ("brti", "monotonic_ns", 549_999_999), ("book", "adapter_proc_seq", 500),
    ("book", "adapter_mono_ns", 599_999_999), ("book", "monotonic_ns", 599_999_999),
])
def test_r8_cross_stream_sequence_and_clock_bounds(tmp_path: Path, stream: str, field: str, value: int) -> None:
    books, ticks, controls, _ = _r8_schema2(tmp_path)
    path = {"book": books, "brti": ticks, "control": controls}[stream]
    rows = _r8_rows(path)
    rows[-1][field] = value
    _r8_write(path, rows)
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert not summary["control_equivalence_certified"]
    assert "missing_or_invalid_raw_processing_clocks" in summary["control_equivalence_unverified_reasons"]


@pytest.mark.parametrize("second_id", [6, 7, 8])
def test_r8_interruption_requires_new_l2_batch(tmp_path: Path, second_id: int) -> None:
    books, _, _, _ = _r8_schema2(tmp_path)
    first, second = _r8_rows(books)
    first.update(l2_batch_id=7, batch_eval_boundary=False)
    for key in ("eval_outcome", "eval_completed_mono_ns", "eval_gate_mono_ns", "eval_fee_confirmed", "eval_fee_multiplier"):
        first.pop(key)
    # The intervening BRTI evaluation cannot run inside an L2 batch.
    second["l2_batch_id"] = second_id
    _r8_write(books, [first, second])
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert not summary["control_equivalence_certified"]
    reasons = summary["control_equivalence_unverified_reasons"]
    assert ("contradictory_eval_schedule_metadata" in reasons) is (second_id <= 7)


@pytest.mark.parametrize("message", [
    {"type": ["ok"]}, {"type": "invalid"}, {"type": "ok", "msg": "bad"},
    {"type": "unsubscribed", "msg": []}, {"type": "list_subscriptions", "msg": ["bad"]},
    {"type": "subscribed", "msg": {"channel": "   "}}, {"type": "ok", "msg": {"channel": ""}},
    {"type": "unsubscribed", "msg": {"channel": 3}},
])
def test_r8_reject_malformed_control_shapes(tmp_path: Path, message: dict) -> None:
    _, _, controls, _ = _r8_schema2(tmp_path)
    [row] = _r8_rows(controls)
    row["ws_message"] = dict(sid=1, seq=1, **message)
    _r8_write(controls, [row])
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert summary["malformed_ws_book_frames_rejected"] == 1
    assert not summary["control_equivalence_certified"]


@pytest.mark.parametrize("bad_batch", [None, 9])
def test_r8_sibling_batches_checked_across_sparse_controls(tmp_path: Path, bad_batch: int | None) -> None:
    books, _, controls, _ = _r8_schema2(tmp_path)
    [ack] = _r8_rows(controls)
    sibling = _r8_rows(books)[0]
    other = "KXBTC15M-26DEC121145-00"
    sibling["ws_message"]["msg"]["market_ticker"] = other
    sibling["ws_message"]["sid"] = 2
    sibling.update(adapter_proc_seq=400, monotonic_ns=400_000_000, adapter_mono_ns=400_000_000)
    if bad_batch is None:
        sibling.pop("l2_batch_id")
    else:
        sibling["l2_batch_id"] = bad_batch
    path = books.parent.parent / f"market={other}" / books.name
    path.parent.mkdir()
    _r8_write(path, [sibling])
    _r8_write(controls, [dict(ack, adapter_proc_seq=450, monotonic_ns=450_000_000,
                               adapter_mono_ns=450_000_000, ws_message=dict(type="ok", sid=3, seq=1)), ack])
    summary = _r8_replay(tmp_path)["dataset_summary"]
    assert not summary["control_equivalence_certified"]
    assert {"malformed_eval_schedule_metadata", "contradictory_eval_schedule_metadata"}.intersection(
        summary["control_equivalence_unverified_reasons"]
    )


def test_r8_interrupted_adapter_batch_cannot_be_reopened(tmp_path: Path) -> None:
    with _r8_live(tmp_path) as (adapter, _, books, _):
        with pytest.raises(json.JSONDecodeError):
            adapter.handle_ws_messages_batch([books[0], ("{", books[0][1])], conn_tag="l2")
        adapter.handle_ws_messages_batch(books[1:], conn_tag="l2")
    path = next(tmp_path.glob("raw/date=*/market=*/orderbook_ws.jsonl"))
    first, second = _r8_rows(path)
    assert first["batch_eval_boundary"] is False and first["eval_outcome"] == "batch_interrupted"
    assert second["l2_batch_id"] > first["l2_batch_id"]
    assert not _r8_replay(tmp_path)["dataset_summary"]["control_equivalence_certified"]
    second["l2_batch_id"] = first["l2_batch_id"]
    _r8_write(path, [first, second])
    reasons = _r8_replay(tmp_path)["dataset_summary"]["control_equivalence_unverified_reasons"]
    assert "contradictory_eval_schedule_metadata" in reasons


def test_r8_coalesced_brti_decision_does_not_trigger_scoring(tmp_path: Path) -> None:
    from kalshi_btc_lab import ws_replay

    _, ticks, _, ticker = _r8_schema2(tmp_path)
    rows = _r8_rows(ticks)
    decision = rows[-1]["brti_eval_decisions"][ticker]
    decision.update(outcome="coalesced_skip")
    decision.pop("fee_confirmed")
    decision.pop("fee_multiplier")
    _r8_write(ticks, rows)
    with patch.object(ws_replay, "_evaluate_single_slot_tick", wraps=ws_replay._evaluate_single_slot_tick) as score:
        _r8_replay(tmp_path)
    assert rows[-1]["received_at_utc"] not in {c.kwargs["decision_utc"] for c in score.call_args_list}
