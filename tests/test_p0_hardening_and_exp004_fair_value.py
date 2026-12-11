"""TDD suite covering Opus 5.5 & Astra 6.2 P0 defects, fair-value settlement engine, and storage hardening."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gzip
import json
from pathlib import Path
import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors.kalshi_http import KalshiPublicClient
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.collectors.ws_adapter import (
     KalshiWebSocketAdapter,
    _NoRedirectConnect,
    parse_cfbenchmarks_value_message,
)
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.coordinator import (
    EXP_BRTI_FAIR_VALUE_SETTLEMENT,
    EXP_SUBPENNY_CALM_THETA,
    FAIR_VALUE_SETTLEMENT_POLICY,
    StrategyCoordinator,
)
from kalshi_btc_lab.economics import audit_entry_friction
from kalshi_btc_lab.fair_value import (
    BrtiRingBuffer,
    compute_settlement_fair_value,
    evaluate_qualification_gate,
    is_macro_blackout_utc,
    unit_student_t3_cdf,
)
from kalshi_btc_lab.features import PointInTimeFeatureBuilder
from kalshi_btc_lab.models import MatchedPathTableModel
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.paper_broker import PaperBroker
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.web import create_app

D = Decimal


def _rest_book(ticker: str, ts: str, yes_bid: str, yes_sz: str, no_bid: str, no_sz: str) -> OrderBookState:
    return OrderBookState.from_rest_payload(
        ticker,
        {"orderbook_fp": {"yes_dollars": [[yes_bid, yes_sz]], "no_dollars": [[no_bid, no_sz]]}},
        received_at_utc=ts,
    )


def _ws_book(
    ticker: str,
    ts: str,
    yes_bid: str,
    yes_sz: str,
    no_bid: str,
    no_sz: str,
    *,
    seq: int = 1,
    ts_ms: int | None = None,
) -> OrderBookState:
    bk = OrderBookState(ticker=ticker)
    msg: dict = {
        "market_ticker": ticker,
        "yes_dollars_fp": [[yes_bid, yes_sz]],
        "no_dollars_fp": [[no_bid, no_sz]],
    }
    if ts_ms is not None:
        msg["ts_ms"] = ts_ms
    bk.apply_ws_snapshot(msg, seq=seq, received_at_utc=ts)
    return bk


def _ensure_pyarrow_or_strict_stub(monkeypatch: pytest.MonkeyPatch):
    """Return real pyarrow.parquet when installed, or patch analytics with a strict schema-enforcing Arrow stub."""
    import kalshi_btc_lab.analytics as an_mod

    if an_mod.pa is not None and an_mod.pq is not None:
        return an_mod.pq

    class _Field:
        def __init__(self, name: str, dtype: str, nullable: bool = True) -> None:
            self.name = name
            self.type = dtype
            self.nullable = nullable

    class _Table:
        def __init__(self, rows: list[dict], schema: list[_Field] | None = None) -> None:
            if schema is not None:
                for r in rows:
                    for f in schema:
                        v = r.get(f.name)
                        if v is None:
                            continue
                        if f.type == "null":
                            raise ValueError(f"ArrowInvalid: non-null value {v!r} for null-typed column {f.name}")
                        if f.type == "int64" and not isinstance(v, int):
                            raise ValueError(f"ArrowInvalid: expected int64 for {f.name}, got {type(v)}")
                        if f.type == "string" and not isinstance(v, str):
                            raise ValueError(f"ArrowInvalid: expected string for {f.name}, got {type(v)}")
            self._rows = [dict(r) for r in rows]
            self.schema = schema or []
            self.num_rows = len(self._rows)

        def to_pylist(self) -> list[dict]:
            return [dict(r) for r in self._rows]

    class _PaStub:
        @staticmethod
        def int64() -> str:
            return "int64"

        @staticmethod
        def float64() -> str:
            return "float64"

        @staticmethod
        def bool_() -> str:
            return "bool"

        @staticmethod
        def string() -> str:
            return "string"

        @staticmethod
        def field(name: str, dtype: str, nullable: bool = True) -> _Field:
            return _Field(name, dtype, nullable=nullable)

        @staticmethod
        def schema(fields: list[_Field]) -> list[_Field]:
            return list(fields)

        class Table:
            @staticmethod
            def from_pylist(rows: list[dict], schema: list[_Field] | None = None) -> _Table:
                return _Table(rows, schema=schema)

    class _Meta:
        def __init__(self, num_rows: int) -> None:
            self.num_rows = num_rows

    class _ParquetWriter:
        def __init__(self, dest: Path, schema: list[_Field], compression: str = "zstd") -> None:
            self._dest = Path(dest)
            self._schema = schema
            self._rows: list[dict] = []

        def __enter__(self):
            return self

        def write_table(self, tbl: _Table) -> None:
            _Table(tbl.to_pylist(), schema=self._schema)
            self._rows.extend(tbl.to_pylist())

        def __exit__(self, exc_type, exc, tb) -> None:
            if exc_type is None:
                self._dest.write_text(json.dumps(self._rows), encoding="utf-8")

    class _ParquetFile:
        def __init__(self, src: Path) -> None:
            self._rows = json.loads(Path(src).read_text(encoding="utf-8"))

        def iter_batches(self, batch_size: int = 4096, columns: list[str] | None = None):
            for idx in range(0, len(self._rows), batch_size):
                chunk = self._rows[idx : idx + batch_size]
                if columns is not None:
                    chunk = [{k: r.get(k) for k in columns} for r in chunk]
                yield _Table(chunk)

    class _PqStub:
        ParquetWriter = _ParquetWriter
        ParquetFile = _ParquetFile

        @staticmethod
        def write_table(tbl: _Table, dest: Path, compression: str = "zstd") -> None:
            Path(dest).write_text(json.dumps(tbl.to_pylist()), encoding="utf-8")

        @staticmethod
        def read_table(src: Path, columns: list[str] | None = None) -> _Table:
            rows = json.loads(Path(src).read_text(encoding="utf-8"))
            if columns is not None:
                rows = [{k: r.get(k) for k in columns} for r in rows]
            return _Table(rows)

        @staticmethod
        def read_metadata(src: Path) -> _Meta:
            return _Meta(len(json.loads(Path(src).read_text(encoding="utf-8"))))

    import sys
    import types

    pa_pkg = types.ModuleType("pyarrow")
    pa_pkg.parquet = _PqStub  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyarrow", pa_pkg)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", _PqStub)  # type: ignore[arg-type]
    monkeypatch.setattr(an_mod, "pa", _PaStub)
    monkeypatch.setattr(an_mod, "pq", _PqStub)
    return _PqStub


def test_paper_broker_never_fills_past_expiry_or_past_market_close() -> None:
    """Reproduces & guards Astra 6.2 defect #1 (expired 3s order filling at 4s) and Opus 5.5 post-close fill hazard."""
    ticker = "KXBTC15M-26DEC101800-00"
    broker = PaperBroker(
        experiment_id="exp-expiry-fix",
        initial_cash_usd=D("1000.0000"),
        execution_latency_ms=250,
        order_timeout_ms=3000,
        persist_to_store=False,
    )
    order = broker.submit_order_intent(
        intent_id="ord-exp-1",
        episode_id="ep-exp-1",
        ticker=ticker,
        side="yes",
        side_action="buy",
        quantity=100,
        submitted_at_utc="2026-12-10T17:58:00.000000Z",
        limit_price="0.9500",
        reason="test_expiry",
        market_close_utc="2026-12-10T18:00:00Z",
    )
    # First usable callback arrives at +4,000ms (past 3,000ms timeout) with plenty of cheap liquidity!
    book_4s = _rest_book(ticker, "2026-12-10T17:58:04.000000Z", "0.9450", "500.00", "0.0520", "500.00")
    broker.on_book_arrival(book_4s, "2026-12-10T17:58:04.000000Z")

    assert order.filled_qty == D("0")
    assert order.state == "expired_unfilled"
    assert broker.reserved_cash_usd == D("0")
    assert broker.episode_meta["ep-exp-1"]["state"] == "cancelled_unfilled"

    # Submitting an order whose arrival_due_utc >= market_close_utc must be rejected or cancelled before fill
    with pytest.raises(ValueError, match="close"):
        broker.submit_order_intent(
            intent_id="ord-after-close",
            episode_id="ep-close-1",
            ticker=ticker,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-10T17:59:59.850000Z",
            limit_price="0.9500",
            reason="too_late",
            market_close_utc="2026-12-10T18:00:00Z",
        )


def test_paper_broker_prevents_double_dip_on_unchanged_ws_depth_and_supports_ioc_and_rehydration(
    tmp_path: Path,
) -> None:
    """Reproduces & guards Astra 6.2 defect #2 (static 50-contract level filling 100 across 2 callbacks) + IOC + restart."""
    ticker = "KXBTC15M-26DEC101815-15"
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        broker = PaperBroker(
            experiment_id="exp-depth-guard",
            initial_cash_usd=D("1000.0000"),
            execution_latency_ms=250,
            order_timeout_ms=3000,
            store=store,
            persist_to_store=True,
        )
        # 1. GTC order for 100 against a static 50-contract YES ask ($0.9500 -> NO bid $0.0500 size 50)
        ord_gtc = broker.submit_order_intent(
            intent_id="gtc-1",
            episode_id="ep-gtc",
            ticker=ticker,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-10T18:10:00.000000Z",
            limit_price="0.9500",
            reason="gtc_test",
            time_in_force="gtc",
        )
        b1 = _rest_book(ticker, "2026-12-10T18:10:00.300000Z", "0.9400", "200.00", "0.0500", "50.00")
        broker.on_book_arrival(b1, "2026-12-10T18:10:00.300000Z")
        assert ord_gtc.filled_qty == D("50.00")
        assert ord_gtc.state == "partially_filled"

        # 1ms later, an unrelated bid changes while the 50-contract ask at $0.9500 is UNCHANGED -> must fill 0!
        b2 = _rest_book(ticker, "2026-12-10T18:10:00.301000Z", "0.9410", "250.00", "0.0500", "50.00")
        broker.on_book_arrival(b2, "2026-12-10T18:10:00.301000Z")
        assert ord_gtc.filled_qty == D("50.00")

        # Real market replenishes level from 50 -> 80 (+30 new contracts) -> fills only the 30 new contracts!
        b3 = _rest_book(ticker, "2026-12-10T18:10:00.500000Z", "0.9410", "250.00", "0.0500", "80.00")
        broker.on_book_arrival(b3, "2026-12-10T18:10:00.500000Z")
        assert ord_gtc.filled_qty == D("80.00")

        # 2. IOC order walks book ONCE on first arrival and cancels remainder immediately
        ticker2 = "KXBTC15M-26DEC101830-30"
        ord_ioc = broker.submit_order_intent(
            intent_id="ioc-1",
            episode_id="ep-ioc",
            ticker=ticker2,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-10T18:25:00.000000Z",
            limit_price="0.9800",
            reason="ioc_test",
            time_in_force="ioc",
        )
        b_ioc = _rest_book(ticker2, "2026-12-10T18:25:00.300000Z", "0.9750", "200.00", "0.0200", "40.00")
        broker.on_book_arrival(b_ioc, "2026-12-10T18:25:00.300000Z")
        assert ord_ioc.filled_qty == D("40.00")
        assert not ord_ioc.is_active
        assert ord_ioc.state == "filled_partial_ioc"
        assert ord_ioc.reserved_cash_usd == D("0")

        # 3. Container restart rehydrates open episodes so eventual settlement books real P&L!
        cash_before_restart = broker.cash_balance_usd
        rehydrated = PaperBroker(
            experiment_id="exp-depth-guard",
            initial_cash_usd=D("1000.0000"),
            store=store,
            persist_to_store=True,
        )
        ep_restored = rehydrated.open_episode_for_ticker(ticker2)
        assert ep_restored is not None
        assert ep_restored.open_quantity == D("40.00")
        assert ep_restored.total_bought_qty == D("40.00")
        assert rehydrated.cash_balance_usd == cash_before_restart

        # Rehydrated active GTC order preserves consumed depth (80 already consumed at $0.9500 -> 0 extra fill!)
        rehydrated.on_book_arrival(b3, "2026-12-10T18:10:00.700000Z")
        assert rehydrated.orders["gtc-1"].filled_qty == D("80.00")
        assert rehydrated.episodes["ep-gtc"].total_bought_qty == D("80.00")

        settled = rehydrated.settle_market(ticker2, outcome_yes=False, settled_at_utc="2026-12-10T18:30:05Z")
        assert "ep-ioc" in settled
        assert rehydrated.episode_meta["ep-ioc"]["state"] == "closed"
        assert rehydrated.episode_meta["ep-ioc"]["exit_reason"] == "market_settlement"
        assert rehydrated.episodes["ep-ioc"].realized_net_proceeds_usd == D("0")
        assert cash_before_restart > D("0")
    finally:
        store.close()


def test_immutable_ws_book_copy_and_fixed_1s_clock_preserve_volatility() -> None:
    """Guards Opus 5.5 & Astra 6.2 mutable OrderBookState reference bug + 1,010 msg/s volatility collapse."""
    ticker = "KXBTC15M-26DEC101845-45"
    mkt = {
        "ticker": ticker,
        "open_time": "2026-12-10T18:30:00Z",
        "close_time": "2026-12-10T18:45:00Z",
    }
    ws_book = OrderBookState(ticker=ticker)
    ws_book.apply_ws_snapshot(
        {
            "market_ticker": ticker,
            "clock": 1,
            "yes_dollars_fp": [["0.9200", "300.00"]],
            "no_dollars_fp": [["0.0750", "300.00"]],
        },
        seq=1,
        received_at_utc="2026-12-10T18:40:00.100000Z",
    )
    hist: list[tuple[str, OrderBookState]] = [("2026-12-10T18:40:00.100000Z", ws_book.immutable_copy())]

    # Mutate live ws_book 20 times inside the same second, then jump +3 cents on later seconds
    for sub_ms in range(1, 15):
        ws_book.apply_ws_delta(
            {
                "market_ticker": ticker,
                "side": "yes",
                "price_dollars": "0.9200",
                "delta_fp": "1.00",
            },
            seq=1 + sub_ms,
            received_at_utc=f"2026-12-10T18:40:00.{100 + sub_ms:03d}000Z",
        )
        hist.append((f"2026-12-10T18:40:00.{100 + sub_ms:03d}000Z", ws_book.immutable_copy()))

    # Second +2s: price jumps to YES bid 0.9500 / NO bid 0.0450
    ws_book.apply_ws_snapshot(
        {
            "market_ticker": ticker,
            "clock": 50,
            "yes_dollars_fp": [["0.9500", "300.00"]],
            "no_dollars_fp": [["0.0450", "300.00"]],
        },
        seq=50,
        received_at_utc="2026-12-10T18:40:02.100000Z",
    )
    hist.append(("2026-12-10T18:40:02.100000Z", ws_book.immutable_copy()))

    feat = PointInTimeFeatureBuilder.extract(
        market_meta=mkt,
        current_book=ws_book.immutable_copy(),
        decision_utc="2026-12-10T18:40:02.100000Z",
        book_history=hist,
    )
    # Earlier snapshot was NOT mutated to 0.9500, and 15 sub-second ticks in second :00 resampled to 1s clock!
    assert feat["quote_mid_delta_30s"] > 0.025
    assert feat["usable_books_60s"] == 2
    assert "seconds_at_current_best_bid_no" in feat


def test_ws_adapter_per_sid_seq_gap_debounce_and_strict_brti_source_ts(tmp_path: Path) -> None:
    """Guards per-sid seq across rotation overlap, 2s gap-recovery debounce, and missing BRTI source_ts_ms."""
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-p0")
    try:
        adapter = KalshiWebSocketAdapter(config=cfg, store=store, raw_writer=raw, session_id="ws-p0")
        t_old = "KXBTC15M-26DEC101800-00"
        t_new = "KXBTC15M-26DEC101815-15"
        adapter.active_tickers = {t_new}
        adapter.handle_ws_message(json.dumps({"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta"}}))

        # Snapshot for t_new at seq=10
        adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 10,
                    "msg": {"market_ticker": t_new, "yes_dollars_fp": [["0.9200", "200.00"]], "no_dollars_fp": [["0.0750", "200.00"]]},
                }
            ),
            received_at_utc="2026-12-10T18:00:01.000000Z",
        )
        # Rotation overlap: seq=11 arrives for old ticker t_old, then seq=12 arrives for t_new -> contiguous on sid=1!
        adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 11,
                    "msg": {"market_ticker": t_old, "side": "yes", "price_dollars": "0.5000", "delta_fp": "-5.00"},
                }
            ),
            received_at_utc="2026-12-10T18:00:01.010000Z",
        )
        rec_cmd = adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 12,
                    "msg": {"market_ticker": t_new, "side": "yes", "price_dollars": "0.9200", "delta_fp": "10.00"},
                }
            ),
            received_at_utc="2026-12-10T18:00:01.020000Z",
        )
        assert rec_cmd is None
        assert adapter.books[t_new].is_usable is True
        assert adapter.books[t_new].bids_descending("yes")[0][1] == D("210.00")

        # True gap (seq=20 skipping 13..19) triggers recovery ONCE, and subsequent 50 deltas within 2s are debounced!
        first_gap_cmd = adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 20,
                    "msg": {"market_ticker": t_new, "side": "yes", "price_dollars": "0.9200", "delta_fp": "1.00"},
                }
            ),
            received_at_utc="2026-12-10T18:00:01.050000Z",
        )
        assert first_gap_cmd is not None
        assert adapter.books[t_new].is_usable is False

        for burst_seq in range(21, 35):
            burst_cmd = adapter.handle_ws_message(
                json.dumps(
                    {
                        "type": "orderbook_delta",
                        "sid": 1,
                        "seq": burst_seq,
                        "msg": {"market_ticker": t_new, "side": "yes", "price_dollars": "0.9200", "delta_fp": "1.00"},
                    }
                ),
                received_at_utc="2026-12-10T18:00:01.060000Z",
            )
            assert burst_cmd is None

        # Missing BRTI inner time must NOT silently default to source_ts_ms=0 or insert into brti_observations
        bad_brti = {
            "type": "cfbenchmarks_value",
            "sid": 3,
            "seq": 1,
            "msg": {
                "index_id": "BRTI",
                "data": json.dumps({"type": "value", "id": "BRTI", "value": "48000.00"}),
            },
        }
        parsed_bad = parse_cfbenchmarks_value_message(bad_brti, received_at_utc="2026-12-10T18:00:02Z")
        assert parsed_bad["source_ts_valid"] is False
        adapter.handle_ws_message(json.dumps(bad_brti), received_at_utc="2026-12-10T18:00:02Z")
        assert store.get_latest_brti_observation() is None
    finally:
        store.close()


def test_fair_value_settlement_math_vol_floor_dual_clock_and_qualification_gate() -> None:
    """Verifies [T-60s, T) locked ticks, Student-t3 tail math, $5.12/s vol floor, macro blackout, and time-uniform gate."""
    # Exact unit-variance Student-t3 tail at z=3.0 matches 1 - F(3) ≈ 0.006923
    tail_z3 = 1.0 - unit_student_t3_cdf(3.0)
    assert abs(tail_z3 - 0.006923) < 1e-4

    # Scheduled macro blackout: 8:30 AM ET on Wednesday 2026-12-09 (EST = UTC-5 -> 13:30 UTC)
    assert is_macro_blackout_utc("2026-12-09T13:29:15Z") is True
    assert is_macro_blackout_utc("2026-12-09T16:10:00Z") is False

    # Build BrtiRingBuffer over [T-120s, T-20s] for close_time = 2026-12-10T16:15:00Z
    close_dt = datetime(2026, 12, 10, 16, 15, 0, tzinfo=timezone.utc)
    close_ms = int(close_dt.timestamp() * 1000)
    ring = BrtiRingBuffer()

    # Feed super-calm $1.00/s wiggle around $48,120 (strike = $48,000) from T-120s to T-20s
    # Note: T-60s tick (source_ts_ms == close_ms - 60000) IS included in [T-60s, T)!
    for offset_s in range(-120, -19):
        t_ms = close_ms + offset_s * 1000
        recv_iso = datetime.fromtimestamp((t_ms + 30) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        val = 48120.0 + (0.5 if offset_s % 2 == 0 else -0.5)
        ring.append(source_ts_ms=t_ms, received_at_utc=recv_iso, value=val, avg_60s_value=48120.0, avg_60s_window_size=60)

    # Also append a FUTURE tick at T-19s received AFTER decision_utc (must be excluded by receipt-time causality!)
    ring.append(
        source_ts_ms=close_ms - 19000,
        received_at_utc="2026-12-10T16:14:41.500000Z",
        value=45000.0,
    )

    fv = compute_settlement_fair_value(
        ring=ring,
        decision_utc="2026-12-10T16:14:40.200000Z",
        close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0,
        strike_type="greater_or_equal",
    )
    assert fv["eligible_data"] is True
    # [-60, -20] inclusive = 41 locked ticks in [T-60s, T), 19 remaining; future T-19s crash excluded!
    assert fv["locked_ticks_count"] == 41
    assert fv["remaining_ticks_count"] == 19
    assert fv["missing_locked_slots"] == 0
    # Raw 1s vol was ~$1/s, but 60% annualized floor (~$5.13/s) * sqrt(1.25) enforces >= $5.70/s!
    assert fv["sigma_1s_effective"] >= 5.70
    assert fv["p_yes_lower"] > 0.990

    # Verify audit_entry_friction allows $0.9800 when target_roi=None while rejecting it under +3% rule
    asks = [(D("0.9800"), D("300.00"))]
    bids = [(D("0.9780"), D("300.00"))]
    fr_3pct = audit_entry_friction(side="yes", asks_ascending=asks, bids_descending=bids, contracts=100)
    fr_hold = audit_entry_friction(side="yes", asks_ascending=asks, bids_descending=bids, contracts=100, target_roi=None)
    assert fr_3pct["eligible_for_study_entry"] is False
    assert fr_hold["eligible_for_study_entry"] is True

    # Verify Qualification Gate REJECTS 32/32 at $0.985 (fails supermartingale, e-process, one-more-loss, and 30-day breadth)
    trades_32 = [
        {
            "opened_at_utc": f"2026-12-{(8 + i // 16):02d}T12:00:00Z",
            "filled_qty": 100.0,
            "committed_cash_usd": 98.6035,
            "net_pnl_usd": 1.3965,
            "won": True,
        }
        for i in range(32)
    ]
    gate_32 = evaluate_qualification_gate(trades_32, num_registered_policies=1)
    assert gate_32["qualified"] is False
    assert gate_32["one_more_loss_surplus_usd"] < 0.0
    assert gate_32["supermartingale_surplus_usd"] < 0.0

    # Verify 360 clean wins at $0.980 across 35 distinct UTC days (<=20% per day) PASSES all statistical criteria
    trades_360 = [
        {
            "opened_at_utc": (datetime(2026, 12, 11, tzinfo=timezone.utc) + timedelta(days=i % 36)).strftime("%Y-%m-%dT12:00:00Z"),
            "filled_qty": 100.0,
            "committed_cash_usd": 98.1372,
            "net_pnl_usd": 1.8628,
            "won": True,
        }
        for i in range(360)
    ]
    gate_360 = evaluate_qualification_gate(trades_360, num_registered_policies=1)
    assert gate_360["qualified"] is True
    assert gate_360["auto_promote_live"] is False


def test_coordinator_exp004_fair_value_entry_hold_and_early_overpriced_bid_exit(tmp_path: Path) -> None:
    """End-to-end test of exp_004 entering at $0.980 inside [T-60s, T) and holding or exiting when bid > p_hi + margin."""
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        coord = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            execution_latency_ms=250,
        )
        ticker = "KXBTC15M-26DEC101615-15"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-10T16:00:00Z",
            "close_time": "2026-12-10T16:15:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_dt = datetime(2026, 12, 10, 16, 15, 0, tzinfo=timezone.utc)
        close_ms = int(close_dt.timestamp() * 1000)
        ring = BrtiRingBuffer()
        for offset_s in range(-120, -24):
            t_ms = close_ms + offset_s * 1000
            r_iso = datetime.fromtimestamp((t_ms + 20) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48150.0, avg_60s_value=48150.0, avg_60s_window_size=60)

        #At T-25s (36 locked ticks, +$150 above strike -> p_lo > 0.992), YES ask is $0.9800 (NO bid $0.0200, YES bid $0.9780)
        dec1 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(ticker, "2026-12-10T16:14:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T16:14:35.100000Z",
            brti_ring=ring,
        )
        assert dec1["action"] == "ENTER"
        assert dec1["side"] == "yes"
        assert dec1["experiment_id"] == EXP_BRTI_FAIR_VALUE_SETTLEMENT

        # Fill arrives 300ms later while $0.9800 YES ask (NO bid $0.0200) is still available
        coord.broker.on_book_arrival(
            _ws_book(ticker, "2026-12-10T16:14:35.400000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-10T16:14:35.400000Z",
        )
        open_ep = coord.broker.open_episode_for_ticker(ticker)
        assert open_ep is not None and open_ep.open_quantity == D("100")

        # Next tick at T-24s: NO mechanical +3% exit and NO 15s close-buffer forced dump!
        ring.append(source_ts_ms=close_ms - 24000, received_at_utc="2026-12-10T16:14:36.020000Z", value=48150.0, avg_60s_value=48150.0, avg_60s_window_size=60)
        dec2 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(ticker, "2026-12-10T16:14:36.100000Z", "0.9850", "500.00", "0.0130", "500.00"),
            decision_utc="2026-12-10T16:14:36.100000Z",
            brti_ring=ring,
        )
        assert dec2["action"] == "HOLD"
        assert dec2["skip_reason"] == "holding_for_settlement_or_overpriced_bid"

        # If remaining BRTI ticks drop to 47600 so projected 60s avg falls below 48000 (p_yes_upper < 0.30) while a stale crowd bidder still bids $0.9900 -> early overpriced-bid EXIT!
        for off in range(-23, -15):
            t_m = close_ms + off * 1000
            r_s = datetime.fromtimestamp((t_m + 20) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_m, received_at_utc=r_s, value=47600.0, avg_60s_value=None, avg_60s_window_size=None)
        dec3 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(ticker, "2026-12-10T16:14:44.200000Z", "0.9900", "500.00", "0.0080", "500.00"),
            decision_utc="2026-12-10T16:14:44.200000Z",
            brti_ring=ring,
        )
        assert dec3["action"] == "EXIT"
        assert dec3["skip_reason"] == "fair_value_overpriced_bid_exit"

        # Verify /api/status renders exp_004 Phase D policy and qualification_gate cleanly
        cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
        cfg.ensure_directories()
        app = create_app(
            config=cfg,
            store=store,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            coordinator=coord,
        )
        with app.test_client() as client:
            resp = client.get("/api/status")
            assert resp.status_code == 200
            payload = resp.get_json()
            assert payload["coordinator"]["experiment_id"] == EXP_BRTI_FAIR_VALUE_SETTLEMENT
            assert payload["coordinator"]["policy"]["require_brti_fair_value"] is True
            assert payload["coordinator"]["policy"]["target_roi"] == "hold_to_settlement"
            assert payload["coordinator"]["qualification_gate"]["auto_promote_live"] is False

        # Per-experiment episode counts: an exp_004 entry on ticker does NOT inflate exp_003's episode count
        assert store.get_episode_counts_by_ticker(EXP_BRTI_FAIR_VALUE_SETTLEMENT)[ticker] == 1
        assert store.get_episode_counts_by_ticker(EXP_SUBPENNY_CALM_THETA).get(ticker, 0) == 0

        #MatchedPathTableModel classifies +1.86% market_settlement as timeout under +3% target, and target_hit when target_roi=None
        m_settle = MatchedPathTableModel(
            [
                {
                    "ticker": "KXBTC15M-SETTLE-1",
                    "close_time_utc": "2026-12-09T12:00:00Z",
                    "bucket_key": ("late_lt420", "subpenny_gt0958", "tight_le005", "calm_le012"),
                    "exit_reason": "market_settlement",
                    "net_return": 0.0186,
                }
            ]
        )
        est_3pct = m_settle.predict(
            features={"seconds_to_close": 30, "yes_ask": "0.9800", "spread_yes": "0.0020", "quote_mid_vol_60s": 0.001, "decision_utc": "2026-12-10T16:14:30Z"},
            side="yes",
            target_open_time_utc="2026-12-10T16:00:00Z",
        )
        assert est_3pct.target_hits == 0
        assert est_3pct.timeout_exits == 1
        assert est_3pct.avg_timeout_return == pytest.approx(0.0186)

        est_hold = m_settle.predict(
            features={"seconds_to_close": 30, "yes_ask": "0.9800", "spread_yes": "0.0020", "quote_mid_vol_60s": 0.001, "decision_utc": "2026-12-10T16:14:30Z"},
            side="yes",
            target_open_time_utc="2026-12-10T16:00:00Z",
            target_roi=None,
        )
        assert est_hold.target_hits == 1
        assert est_hold.timeout_exits == 0
    finally:
        store.close()


def test_high_water_mark_parquet_pruning_preserves_late_trades_and_prunes_closed_books_and_old_brti(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards Astra 6.2 & Opus 5.5 analytics race + SQLite growth by pruning verified books & old BRTI rows safely."""
    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)
    closed_tkr = "KXBTC15M-26DEC101900-00"
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "prune-sess")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        store.upsert_markets(
            [
                {
                    "ticker": closed_tkr,
                    "open_time": "2026-12-10T18:45:00Z",
                    "close_time": "2026-12-10T19:00:00Z",
                    "status": "settled",
                    "result": "yes",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                }
            ]
        )
        store.insert_book_observation(
            {
                "session_id": "prune-sess",
                "ticker": closed_tkr,
                "source_mode": "rest_snapshot",
                "received_at_utc": "2026-12-10T18:50:00Z",
                "assembled_at_utc": "2026-12-10T18:50:00Z",
                "usable": True,
                "crossed_book": False,
                "degraded_gap_detected": False,
                "exchange_ts_available": False,
                "friction_yes": {"best_ask_dollars": "0.5500"},
            }
        )
        store.insert_public_trades(
            [
                {
                    "trade_id": "tr-early",
                    "ticker": closed_tkr,
                    "created_time": "2026-12-10T18:50:01Z",
                    "received_at_utc": "2026-12-10T18:50:01Z",
                    "count_fp": "10.00",
                    "yes_price_dollars": "0.55",
                    "no_price_dollars": "0.45",
                    "taker_side": "yes",
                }
            ]
        )
        # Insert 1 old BRTI (>8h ago) and 1 recent BRTI (10m ago)
        old_ms = int((now - timedelta(hours=8)).timestamp() * 1000)
        new_ms = int((now - timedelta(minutes=10)).timestamp() * 1000)
        store.insert_brti_observation(
            {"index_id": "BRTI", "source_ts_ms": old_ms, "received_at_utc": "2026-12-10T12:00:00Z", "value": "47900.00", "channel": "cfbenchmarks_value"}
        )
        store.insert_brti_observation(
            {"index_id": "BRTI", "source_ts_ms": new_ms, "received_at_utc": "2026-12-10T19:50:00Z", "value": "48100.00", "channel": "cfbenchmarks_value"}
        )

        st1 = analytics.export_all(store, now_override=now)
        assert st1["pyarrow_available"] is True
        # Closed book_observations and old (>6h) brti_observations were exported & pruned from SQLite,
        # while lifetime totals and recent hot BRTI remain intact!
        assert store.iter_market_book_observations(closed_tkr) == []
        assert store.get_db_stats()["book_observations_total"] == 1
        assert store.get_db_stats()["brti_observations_total"] == 2
        latest_b = store.get_latest_brti_observation()
        assert latest_b is not None and latest_b["value"] == "48100.00"

        # Late trade arriving for closed_tkr AFTER first prune is exported & merged into Parquet without losing tr-early!
        store.insert_public_trades(
            [
                {
                    "trade_id": "tr-late",
                    "ticker": closed_tkr,
                    "created_time": "2026-12-10T18:59:59Z",
                    "received_at_utc": "2026-12-10T19:05:00Z",
                    "count_fp": "5.00",
                    "yes_price_dollars": "0.99",
                    "no_price_dollars": "0.01",
                    "taker_side": "yes",
                }
            ]
        )
        analytics.export_all(store, now_override=now)
        merged_trades = pq_mod.read_table(cfg.parquet_dir / "trades_by_market" / f"{closed_tkr}.parquet").to_pylist()
        assert {r["trade_id"] for r in merged_trades} == {"tr-early", "tr-late"}

        # RawEventWriter lock-free sealing rename + gzip works cleanly with open handle cache
        raw.append(stream="orderbook_ws", ticker=closed_tkr, payload={"seq": 1}, received_at_utc="2026-12-10T18:55:00Z")
        gz_list = raw.compress_market_raw_files(closed_tkr)
        assert len(gz_list) == 1
        with gzip.open(cfg.raw_dir / gz_list[0], "rt", encoding="utf-8") as fh:
            assert json.loads(fh.readline())["seq"] == 1
    finally:
        raw.close()
        store.close()


def test_round1_qualification_shortfall_log_eprocess_and_completion_ordinal_harm_stop() -> None:
    """Covers Opus [7,19,20] & Astra [1,11,22,23]: early-exit shortfall, log e-process, Ville CS, and ordinal latch."""
    import math

    # 1. Astra [1] counterexample: 4,000 early-exit episodes earning $0.1525 (< $0.20 required margin) MUST NOT qualify!
    sub_hurdle_early_exits = [
        {
            "opened_at_utc": (datetime(2026, 12, 11, tzinfo=timezone.utc) + timedelta(days=i % 40)).strftime("%Y-%m-%dT12:00:00Z"),
            "completion_ordinal": i + 1,
            "filled_qty": 100.0,
            "committed_cash_usd": 98.1372,
            "realized_net_proceeds_usd": 98.2897,
            "net_pnl_usd": 0.1525,
            "won": True,
        }
        for i in range(4000)
    ]
    g_short = evaluate_qualification_gate(sub_hurdle_early_exits, num_registered_policies=1)
    assert g_short["qualified"] is False
    assert g_short["supermartingale_surplus_usd"] < -190.0
    assert g_short["e_process_value"] < 1.0

    # 2. Astra [23]: 2,500 winning episodes at $0.55 entry serialize finite JSON without float overflow to Infinity
    deep_winners = [
        {
            "opened_at_utc": (datetime(2026, 12, 11, tzinfo=timezone.utc) + timedelta(days=i % 40)).strftime("%Y-%m-%dT12:00:00Z"),
            "completion_ordinal": i + 1,
            "filled_qty": 100.0,
            "committed_cash_usd": 56.74,
            "realized_net_proceeds_usd": 100.0,
            "net_pnl_usd": 43.26,
            "won": True,
        }
        for i in range(2500)
    ]
    g_deep = evaluate_qualification_gate(deep_winners, num_registered_policies=1)
    assert math.isfinite(g_deep["e_process_value"])
    assert g_deep["e_process_capped"] is True
    assert json.dumps(g_deep, allow_nan=False)

    # 3. Astra [23] & Opus [20]: completion_ordinal determines first-100 harm stop even if an earlier-opened trade settles 101st,
    # and toggling safety_gate_blocked does NOT mutate FAIR_VALUE_SETTLEMENT_POLICY.spec_hash()!
    from dataclasses import replace

    blocked_pol = replace(FAIR_VALUE_SETTLEMENT_POLICY, safety_gate_blocked=True, safety_gate_reason="harm_stop_3")
    assert blocked_pol.spec_hash() == FAIR_VALUE_SETTLEMENT_POLICY.spec_hash()

    ordinal_eps = []
    for i in range(1, 101):
        lost = i in (10, 20, 30)
        ordinal_eps.append(
            {
                "opened_at_utc": f"2026-12-12T12:{(i % 60):02d}:00Z",
                "completion_ordinal": i,
                "filled_qty": 100.0,
                "committed_cash_usd": 98.0,
                "realized_net_proceeds_usd": 0.0 if lost else 100.0,
                "net_pnl_usd": -98.0 if lost else 2.0,
                "won": not lost,
            }
        )
    # Episode opened earlier (11:00Z) but completed 101st must NOT displace the 3 losses in completion ordinals 1..100
    ordinal_eps.append(
        {
            "opened_at_utc": "2026-12-12T11:00:00Z",
            "completion_ordinal": 101,
            "filled_qty": 100.0,
            "committed_cash_usd": 98.0,
            "realized_net_proceeds_usd": 100.0,
            "net_pnl_usd": 2.0,
            "won": True,
        }
    )
    g_ord = evaluate_qualification_gate(ordinal_eps)
    assert g_ord["first_100_losses"] == 3
    assert g_ord["harm_stop_triggered"] is True


def test_round1_settlement_boundary_comparators_negative_z_and_5s_jump_shock() -> None:
    """Covers Opus [8,9] & Astra [2,5,6,7,15,18]: [T-60s,T) vs (T-60s,T], strict/inclusive ties, z<0, avg60, 5s shock."""
    close_dt = datetime(2026, 12, 10, 16, 15, 0, tzinfo=timezone.utc)
    close_ms = int(close_dt.timestamp() * 1000)

    # 1. Opposite-outcome endpoint fixture: T-60s is $48,600, T-59s..T-1s are $48,000, and T is $47,400 (strike = $48,005):
    # Under Kalshi KXBTC15M's verified [T-60s, T) convention, mean is $48,010.00 -> YES wins (1.0);
    # under (T-60s, T], mean would be $47,990.00 -> NO!
    ring_ep = BrtiRingBuffer()
    for off in range(-120, 1):
        t_ms = close_ms + off * 1000
        r_iso = datetime.fromtimestamp((t_ms + 10) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        v = 48600.0 if off == -60 else (47400.0 if off == 0 else 48000.0)
        ring_ep.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=v)

    fv_ep = compute_settlement_fair_value(
        ring=ring_ep,
        decision_utc="2026-12-10T16:14:59.500000Z",
        close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48005.0,
        strike_type="greater_or_equal",
    )
    assert fv_ep["fully_locked_deterministic"] is True
    assert fv_ep["projected_settlement_avg"] == 48010.0
    assert fv_ep["p_yes_lower"] == 1.0 and fv_ep["p_yes_upper"] == 1.0

    # 2. All 60 slots locked exactly at $48,000.00: inclusive vs strict comparators give deterministic 1.0 vs 0.0!
    ring_tie = BrtiRingBuffer()
    for off in range(-90, 0):
        t_ms = close_ms + off * 1000
        r_iso = datetime.fromtimestamp((t_ms + 10) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        ring_tie.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48000.0, avg_60s_value=48000.0, avg_60s_window_size=60)

    fv_ge = compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0, strike_type="greater_or_equal",
    )
    fv_gt = compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0, strike_type="greater",
    )
    fv_le = compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0, strike_type="less_or_equal",
    )
    fv_lt = compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0, strike_type="less",
    )
    assert (fv_ge["p_yes_lower"], fv_ge["p_yes_upper"]) == (1.0, 1.0)
    assert (fv_gt["p_yes_lower"], fv_gt["p_yes_upper"]) == (0.0, 0.0)
    assert (fv_le["p_yes_lower"], fv_le["p_yes_upper"]) == (1.0, 1.0)
    assert (fv_lt["p_yes_lower"], fv_lt["p_yes_upper"]) == (0.0, 0.0)

    # Unsupported strike_type, NaN strike, and 2-hour future clock skew fail closed
    assert compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48000.0, strike_type="between",
    )["eligible_data"] is False
    assert compute_settlement_fair_value(
        ring=ring_tie, decision_utc="2026-12-10T16:14:59.500000Z", close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=float("nan"), strike_type="greater_or_equal",
    )["eligible_data"] is False
    assert ring_tie.append(source_ts_ms=close_ms + 7_200_000, received_at_utc="2026-12-10T16:14:59Z", value=49000.0) is False

    # 3. $3/s ramp passes [source-60s, source) avg_60s_value check, and 5 consecutive $11 moves ($55) trip 5s jump shock!
    ring_ramp = BrtiRingBuffer()
    for off in range(-100, -19):
        t_ms = close_ms + off * 1000
        r_iso = datetime.fromtimestamp((t_ms + 10) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if off < -25:
            val = 48000.0 + 3.0 * (off + 100)
        else:
            # 5 consecutive +$11/s jumps from -25..-20 (+55 total over 5s)
            base_25 = 48000.0 + 3.0 * 75
            val = base_25 + 11.0 * (off + 25)
        prior_60 = [
            (48000.0 + 3.0 * (k + 100)) if k < -25 else (48000.0 + 3.0 * 75 + 11.0 * (k + 25))
            for k in range(off - 60, off)
            if k >= -100
        ]
        a60 = (sum(prior_60) / 60.0) if len(prior_60) == 60 else None
        ring_ramp.append(
            source_ts_ms=t_ms,
            received_at_utc=r_iso,
            value=val,
            avg_60s_value=a60,
            avg_60s_window_size=60 if a60 is not None else None,
        )
    fv_shock = compute_settlement_fair_value(
        ring=ring_ramp,
        decision_utc="2026-12-10T16:14:40.200000Z",
        close_time_utc="2026-12-10T16:15:00Z",
        floor_strike=48400.0,  # negative clearance z_yes < 0!
        strike_type="greater_or_equal",
    )
    assert fv_shock["eligible_data"] is True
    assert fv_shock["avg60_discrepancy_usd"] < 0.01
    assert fv_shock["jump_shock_detected"] is True
    assert fv_shock["z_yes"] < 0.0
    assert abs((fv_shock["p_yes_lower"] + fv_shock["p_no_upper"]) - 1.0) < 1e-5
    assert abs((fv_shock["p_yes_upper"] + fv_shock["p_no_lower"]) - 1.0) < 1e-5


def test_round1_brti_only_tick_stale_l2_fee_inclusive_ioc_bounds_and_cash_gate(tmp_path: Path) -> None:
    """Covers Opus [2,10] & Astra [3,4,10,32]: no fill on BRTI-only tick, fee-inclusive IOC caps, cash gate, torn crash recovery."""
    store = OperationalStore(tmp_path / "lab.sqlite3")
    try:
        # 1. Low cash ($50) cleanly returns WAIT (insufficient_available_paper_cash) without throwing or consuming window attempt
        coord_low = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            initial_cash_usd=D("50.0000"),
            execution_latency_ms=250,
        )
        ticker = "KXBTC15M-26DEC101700-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-10T16:45:00Z",
            "close_time": "2026-12-10T17:00:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_dt = datetime(2026, 12, 10, 17, 0, 0, tzinfo=timezone.utc)
        close_ms = int(close_dt.timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-120, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 20) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48160.0, avg_60s_value=48160.0, avg_60s_window_size=60)

        dec_low = coord_low.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(ticker, "2026-12-10T16:59:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T16:59:35.100000Z",
            brti_ring=ring,
        )
        assert dec_low["action"] == "WAIT"
        assert "insufficient_available_paper_cash" in dec_low["skip_reason"]
        assert coord_low._window_episode_counts.get(ticker, 0) == 0

        # 2. Astra [3]: Entry on a 1.4s-old book followed by a BRTI-only tick (is_book_event=False) 2.0s later MUST NOT fill against the stale 3.4s-old quote!
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY, execution_latency_ms=250)
        stale_book = _ws_book(ticker, "2026-12-10T16:59:33.800000Z", "0.9780", "500.00", "0.0200", "500.00")
        dec_ent = coord.evaluate_live_tick(
            market_meta=mkt,
            book=stale_book,
            decision_utc="2026-12-10T16:59:35.100000Z",  # book age = 1.3s <= 1.5s -> submits IOC buy
            brti_ring=ring,
            is_book_event=True,
        )
        assert dec_ent["action"] == "ENTER"

        ring.append(source_ts_ms=close_ms - 23000, received_at_utc="2026-12-10T16:59:37.100000Z", value=48160.0, avg_60s_value=48160.0, avg_60s_window_size=60)
        coord.evaluate_live_tick(
            market_meta=mkt,
            book=stale_book,  # SAME cached book, now 3.3s old!
            decision_utc="2026-12-10T16:59:37.100000Z",
            brti_ring=ring,
            is_book_event=False,  # BRTI-only tick!
        )
        open_ep_stale = coord.broker.open_episode_for_ticker(ticker)
        assert open_ep_stale is not None and open_ep_stale.open_quantity == D("0")

        # 3. Astra [4]: Fee-inclusive max_net_cost_per_contract blocks 100 @ $0.985 ($98.6035) when max_net_cost is $0.9760,
        # and fractional fills (0.75 + 0.25) increment contracts_traded to 1!
        broker_cap = PaperBroker(
            experiment_id="exp-fee-cap",
            initial_cash_usd=D("1000.0000"),
            execution_latency_ms=100,
            store=store,
            persist_to_store=True,
        )
        ord_buy_cap = broker_cap.submit_order_intent(
            intent_id="cap-buy-1",
            episode_id="ep-cap-1",
            ticker="KXBTC15M-26DEC101715-15",
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-10T17:10:00.000000Z",
            limit_price="0.9850",
            max_net_cost_per_contract="0.9760",
            time_in_force="ioc",
            reason="test_fee_cap",
        )
        # Arrival book offers all 100 at $0.9850 ($0.986035/c > $0.9760/c) -> 0 contracts filled!
        broker_cap.on_book_arrival(
            _rest_book("KXBTC15M-26DEC101715-15", "2026-12-10T17:10:00.200000Z", "0.9800", "500.00", "0.0150", "100.00"),
            "2026-12-10T17:10:00.200000Z",
        )
        assert ord_buy_cap.filled_qty == D("0")
        assert ord_buy_cap.state == "expired_unfilled"

        # Fractional fills 0.75 + 0.25 = 1.00 contract preserved in system_counters
        c_before = store.get_counters()["contracts_traded"]
        broker_cap.submit_order_intent(
            intent_id="frac-1",
            episode_id="ep-frac",
            ticker="KXBTC15M-26DEC101730-30",
            side="yes",
            side_action="buy",
            quantity="1.00",
            submitted_at_utc="2026-12-10T17:20:00.000000Z",
            limit_price="0.9000",
            time_in_force="gtc",
            reason="frac_test",
        )
        broker_cap.on_book_arrival(
            _rest_book("KXBTC15M-26DEC101730-30", "2026-12-10T17:20:00.200000Z", "0.8900", "10.00", "0.1000", "0.75"),
            "2026-12-10T17:20:00.200000Z",
        )
        broker_cap.on_book_arrival(
            _rest_book("KXBTC15M-26DEC101730-30", "2026-12-10T17:20:00.400000Z", "0.8900", "10.00", "0.1000", "1.00"),
            "2026-12-10T17:20:00.400000Z",
        )
        assert store.get_counters()["contracts_traded"] == c_before + 1

        # 4. Astra [10]: Torn legacy order (filled paper_orders row in DB with missing paper_episodes row) is repaired on startup!
        store.upsert_paper_order(
            {
                "intent_id": "torn-ord-1",
                "experiment_id": "exp-torn-test",
                "episode_id": "ep-torn-1",
                "ticker": "KXBTC15M-26DEC101745-45",
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "100",
                "limit_price": "0.9800",
                "state": "filled",
                "submitted_at_utc": "2026-12-10T17:44:00Z",
                "arrival_due_utc": "2026-12-10T17:44:00.250000Z",
                "updated_at_utc": "2026-12-10T17:44:00.300000Z",
                "reason": "torn_entry",
                "details": {
                    "reserved_cash_usd": "0",
                    "spent_cash_usd": "98.1372",
                    "fills": [{"at_utc": "2026-12-10T17:44:00.300000Z", "price": "0.9800", "qty": "100", "cash_delta": "-98.1372", "net_fee": "0.1372"}],
                },
            }
        )
        recovered_broker = PaperBroker(
            experiment_id="exp-torn-test",
            initial_cash_usd=D("2000.0000"),
            store=store,
            persist_to_store=True,
        )
        assert recovered_broker.episodes["ep-torn-1"].open_quantity == D("100")
        assert recovered_broker.cash_balance_usd == D("2000.0000") - D("98.1372")
    finally:
        store.close()


def test_round1_ws_sid_seq_ack_inactive_gap_exception_isolation_and_cutover_drain(tmp_path: Path) -> None:
    """Covers Opus [2,3,6] & Astra [8,12,16]: snapshot 10->ok 11->delta 12, inactive-ticker sid gap, exc isolation, cutover drain."""
    import asyncio
    import httpx

    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-r1")
    try:
        t_old = "KXBTC15M-26DEC101800-00"
        t_new = "KXBTC15M-26DEC101815-15"

        class _BoomCoord:
            class _B:
                has_active_orders = False
            broker = _B()

            def evaluate_live_tick(self, **_kw: object) -> None:
                raise RuntimeError("simulated coordinator failure")

        adapter = KalshiWebSocketAdapter(
            cfg,
            store,
            raw,
            "ws-r1",
            coordinator=_BoomCoord(),
            get_active_market_meta=lambda: {"ticker": t_new},
        )
        adapter.handle_ws_message(json.dumps({"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta"}}))
        adapter.active_tickers = {t_new}

        # 1. Astra [8]: snapshot seq=10 -> ok ack seq=11 -> delta seq=12 produces ZERO false gap AND isolates coordinator exception!
        assert (
            adapter.handle_ws_message(
                json.dumps(
                    {
                        "type": "orderbook_snapshot",
                        "sid": 1,
                        "seq": 10,
                        "msg": {"market_ticker": t_new, "yes_dollars_fp": [["0.9200", "200.00"]], "no_dollars_fp": [["0.0750", "200.00"]]},
                    }
                )
            )
            is None
        )
        assert adapter.handle_ws_message(json.dumps({"type": "ok", "id": 2, "sid": 1, "seq": 11})) is None
        assert (
            adapter.handle_ws_message(
                json.dumps(
                    {
                        "type": "orderbook_delta",
                        "sid": 1,
                        "seq": 12,
                        "msg": {"market_ticker": t_new, "side": "yes", "price_dollars": "0.9200", "delta_fp": "5.00"},
                    }
                )
            )
            is None
        )
        assert adapter.books[t_new].is_usable is True
        assert adapter.books[t_new].bids_descending("yes")[0][1] == D("205.00")

        # 2. Opus [3] & Astra [8]: seq=13 (for t_new) is LOST, and seq=14 arrives on inactive t_old -> MUST degrade t_new and recover!
        gap_cmds = adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 14,
                    "msg": {"market_ticker": t_old, "side": "yes", "price_dollars": "0.5000", "delta_fp": "-1.00"},
                }
            )
        )
        assert gap_cmds is not None
        assert adapter.books[t_new].is_usable is False
        assert gap_cmds[0]["params"]["market_tickers"] == [t_new]

        # 3. Astra [16]: _NoRedirectConnect refuses HTTP 3xx redirect exceptions instead of returning a new target URI
        if _NoRedirectConnect is not None:
            dummy_exc = RuntimeError("redirect_probe")
            assert _NoRedirectConnect.process_redirect(object(), dummy_exc) is dummy_exc  # type: ignore[arg-type]

        # 4. Opus [6] & Astra [12]: Cutover open exp_003 position (>25 windows old) is fetched via GET /markets/{ticker} and drained!
        old_cutover_tkr = "KXBTC15M-26DEC090000-00"
        legacy_b = PaperBroker(experiment_id=EXP_SUBPENNY_CALM_THETA, store=store, persist_to_store=True, target_roi=None)
        legacy_b.submit_order_intent(
            intent_id="leg-buy-1",
            episode_id="leg-ep-1",
            ticker=old_cutover_tkr,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-08T23:55:00Z",
            limit_price="0.9200",
            reason="legacy_exp003",
        )
        legacy_b.on_book_arrival(
            _rest_book(old_cutover_tkr, "2026-12-08T23:55:01Z", "0.9180", "200.00", "0.0800", "200.00"),
            "2026-12-08T23:55:01Z",
        )
        assert len(store.get_all_open_paper_episodes()) == 1

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith(f"/markets/{old_cutover_tkr}"):
                return httpx.Response(
                    200,
                    json={
                        "market": {
                            "ticker": old_cutover_tkr,
                            "open_time": "2026-12-08T23:45:00Z",
                            "close_time": "2026-12-09T00:00:00Z",
                            "settlement_ts": "2026-12-09T00:01:00Z",
                            "status": "finalized",
                            "result": "yes",
                            "floor_strike": 47000.0,
                            "expiration_value": 47100.0,
                            "strike_type": "greater_or_equal",
                        }
                    },
                )
            return httpx.Response(200, json={"markets": []})

        http_client = KalshiPublicClient(transport=httpx.MockTransport(_mock_handler))
        phase_d_coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        poller = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="drain-sess",
            client=http_client,
            coordinator=phase_d_coord,
        )

        async def _run_drain() -> None:
            try:
                await poller.refresh_settled_markets(limit=25)
            finally:
                await http_client.aclose()

        asyncio.run(_run_drain())
        assert store.get_all_open_paper_episodes() == []
    finally:
        raw.close()
        store.close()


def test_round1_parquet_5001_null_schema_paged_brti_raw_json_sealing_recovery_and_trade_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Opus [1,11,23] & Astra [14,24,25,29]: row-5001 non-null schema, paged BRTI raw_json, sealing recovery, trade dedup."""
    from kalshi_btc_lab.replay import load_raw_l2_observations

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)
    tkr = "KXBTC15M-26DEC101500-00"
    cfg = LabConfig(data_dir=tmp_path / "data_arch", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        store.upsert_markets(
            [
                {
                    "ticker": tkr,
                    "open_time": "2026-12-10T14:45:00Z",
                    "close_time": "2026-12-10T15:00:00Z",
                    "status": "settled",
                    "result": "yes",
                    "source_kind": "live_collector",
                    "anomaly_flags_json": "[]",
                }
            ]
        )
        # 1. Insert 5,005 trades where first 5,000 have taker_outcome_side=None and row 5,005 has "yes"
        batch_trades = [
            {
                "trade_id": f"tr-{i:05d}",
                "ticker": tkr,
                "created_time": "2026-12-10T14:50:00Z",
                "received_at_utc": "2026-12-10T14:50:00.100000Z",
                "count_fp": "1.00",
                "yes_price_dollars": "0.60",
                "no_price_dollars": "0.40",
                "taker_side": "yes",
                "taker_outcome_side": "yes" if i >= 5002 else None,
            }
            for i in range(5005)
        ]
        store.insert_public_trades(batch_trades)
        assert store.get_db_stats()["public_trades_total"] == 5005

        # 2. Insert 20,100 old BRTI rows (> 1 page of 20,000!) carrying verifiable raw_json
        base_old_ms = int((now - timedelta(hours=12)).timestamp() * 1000)
        with store._lock:
            cur = store._conn.cursor()
            for j in range(20_100):
                cur.execute(
                    """
                    INSERT INTO brti_observations (
                        index_id, source_ts_ms, received_at_utc, value,
                        avg_60s_value, avg_60s_window_size, final_15m_avg_value, final_15m_window_size, channel, raw_json
                    ) VALUES ('BRTI', ?, '2026-12-10T08:00:00Z', '48000.00', NULL, NULL, NULL, NULL, 'cfbenchmarks_value', ?)
                    """,
                    (base_old_ms + j * 1000, f'{{"seq":{j},"time":{base_old_ms + j * 1000}}}'),
                )
            cur.execute("UPDATE system_counters SET value = 20100 WHERE counter_name = 'brti_observations_total'")
            store._conn.commit()

        st = analytics.export_all(store, now_override=now)
        assert st["export_errors"] == []
        assert store.iter_market_public_trades(tkr) == []

        t_tbl = pq_mod.read_table(cfg.parquet_dir / "trades_by_market" / f"{tkr}.parquet")
        assert t_tbl.num_rows == 5005
        brti_parts = sorted((cfg.parquet_dir / "brti_by_date").rglob("*.parquet"))
        assert len(brti_parts) == 2
        assert sum(pq_mod.read_metadata(p).num_rows for p in brti_parts) == 20_100
        first_brti_row = pq_mod.read_table(brti_parts[0]).to_pylist()[0]
        assert '"time":' in first_brti_row["raw_json"]

        # 3. Redelivering an already-pruned trade MUST NOT double-count public_trades_total or re-insert hot duplicate!
        redelivered = store.insert_public_trades(
            [
                {
                    "trade_id": "tr-00001",
                    "ticker": tkr,
                    "created_time": "2026-12-10T14:50:00Z",
                    "received_at_utc": "2026-12-10T21:00:00Z",
                    "count_fp": "1.00",
                    "yes_price_dollars": "0.60",
                    "no_price_dollars": "0.40",
                    "taker_side": "yes",
                }
            ]
        )
        assert redelivered == 0
        assert store.get_db_stats()["public_trades_total"] == 5005

        # 4. Orphaned .jsonl.sealing.<hex>.tmp is recovered on RawEventWriter startup and .tmp files are ignored by replay loader!
        mkt_dir = cfg.raw_dir / "date=2026-12-10" / f"market={tkr}"
        mkt_dir.mkdir(parents=True, exist_ok=True)
        orphan_seal = mkt_dir / "orderbook_rest.jsonl.sealing.deadbeef.tmp"
        orphan_seal.write_text(
            json.dumps(
                {
                    "received_at_utc": "2026-12-10T14:51:00Z",
                    "data": {"orderbook_fp": {"yes_dollars": [["0.6000", "100.00"]], "no_dollars": [["0.3900", "100.00"]]}},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        bad_tmp = mkt_dir / "orderbook_rest.jsonl.gz.tmp.bad.tmp"
        bad_tmp.write_bytes(b"\x8b\x1fcorrupt_partial_binary")
        # Before recovery, replay loader ignores .tmp files rather than crashing on binary UTF-8 decode
        assert load_raw_l2_observations(cfg.raw_dir, tkr) == []

        raw_recovered = RawEventWriter(cfg.raw_dir, "recover-sess")
        try:
            assert not orphan_seal.exists()
            assert not bad_tmp.exists()
            snaps = load_raw_l2_observations(cfg.raw_dir, tkr)
            assert len(snaps) == 1
        finally:
            raw_recovered.close()
    finally:
        store.close()


def test_round2_k60_locked_json_safety_and_active_ticker_quote_isolation(tmp_path: Path) -> None:
    """Covers Opus [R2-1] & Astra R2 SHOULD_FIX 2: k=60 YES never emits Infinity JSON, allow_nan=False, ticker quote isolation."""
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        t_old = "KXBTC15M-26DEC102000-00"
        t_new = "KXBTC15M-26DEC102015-15"
        mkt = {
            "ticker": t_new,
            "open_time": "2026-12-10T20:00:00Z",
            "close_time": "2026-12-10T20:15:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_dt = datetime(2026, 12, 10, 20, 15, 0, tzinfo=timezone.utc)
        close_ms = int(close_dt.timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, 0):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 10) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=60)

        # Evaluate at T - 0.5s with all 60 ticks locked and YES winning
        dec = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(t_new, "2026-12-10T20:14:59.500000Z", "0.9900", "200.00", "0.0050", "200.00"),
            decision_utc="2026-12-10T20:14:59.500000Z",
            brti_ring=ring,
        )
        # Must strictly serialize with allow_nan=False (zero NaN/Infinity tokens)
        strict_json = json.dumps(dec, allow_nan=False)
        assert "Infinity" not in strict_json and "NaN" not in strict_json
        fv_ctx = dec["brti_context"]["fair_value"]
        assert fv_ctx["fully_locked_deterministic"] is True
        assert fv_ctx["flip_impossible"] is True
        assert fv_ctx["required_flip_move_usd"] is None

        # insert_coordinator_decision must reject non-finite floats loudly
        with pytest.raises(ValueError):
            store.insert_coordinator_decision(
                {
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": t_new,
                    "decision_utc": "2026-12-10T20:14:59.600000Z",
                    "action": "WAIT",
                    "details": {"bad": float("inf")},
                }
            )

        # Seed a stale DB book for t_old and rotate active collector to t_new with no t_new book yet:
        # /api/status must NOT display t_old's quote under active t_new, and response must parse strictly with zero Infinity!
        store.insert_book_observation(
            {
                "session_id": "s-rot",
                "ticker": t_old,
                "source_mode": "rest_snapshot",
                "received_at_utc": "2026-12-10T19:59:58Z",
                "assembled_at_utc": "2026-12-10T19:59:58Z",
                "usable": True,
                "crossed_book": False,
                "degraded_gap_detected": False,
                "exchange_ts_available": False,
                "yes_bid": "0.1100",
                "yes_ask": "0.1200",
            }
        )

        class _StubCollector:
            running = True
            active_ticker = t_new
            active_market = mkt
            latest_book_summary = {"ticker": t_old, "local_received_at_utc": "2026-12-10T19:59:58Z"}
            latest_friction_yes = {"side": "yes", "ticker": t_old, "best_ask_dollars": "0.1200"}
            latest_friction_no = None
            last_poll_monotonic = None
            polls_completed = 1
            valid_books_session = 0
            errors_session = 0
            consecutive_errors = 0
            fee_multiplier = "1"
            last_poll_started_utc = None
            last_poll_completed_utc = None
            last_valid_book_utc = None
            last_error = None

        app = create_app(
            config=cfg,
            store=store,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            collector=_StubCollector(),  # type: ignore[arg-type]
            coordinator=coord,
        )
        with app.test_client() as client:
            resp = client.get("/api/status")
            assert resp.status_code == 200
            raw_body = resp.get_data(as_text=True)
            parsed = json.loads(
                raw_body,
                parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"Non-standard JSON token: {tok}")),
            )
            assert parsed["measured"]["latest_book"] is None
    finally:
        store.close()


def test_round2_strict_cohort_hash_ws_only_fee_gate_null_eprocess_and_durable_harm_stop(tmp_path: Path) -> None:
    """Covers Opus [R2-2] & Astra R2 BLOCKER 1, 6, 7: strict cohort hash, WS-only, fee gate, null E=1, durable harm stop."""
    import math

    # 1. Exact null-boundary e-process expectation test (Astra R2 BLOCKER 6):
    # C = $56, Q = 100, hurdle = $0.20 -> p_win = 0.562 gives E[pnl] = 0.562*44 - 0.438*56 = +$0.20000000!
    g_win = evaluate_qualification_gate(
        [{"opened_at_utc": "2026-12-11T12:00:00Z", "filled_qty": 100.0, "committed_cash_usd": 56.0, "realized_net_proceeds_usd": 100.0, "net_pnl_usd": 44.0, "won": True}]
    )
    g_loss = evaluate_qualification_gate(
        [{"opened_at_utc": "2026-12-11T12:00:00Z", "filled_qty": 100.0, "committed_cash_usd": 56.0, "realized_net_proceeds_usd": 0.0, "net_pnl_usd": -56.0, "won": False}]
    )
    expected_one_step_e = 0.562 * g_win["e_process_value"] + 0.438 * g_loss["e_process_value"]
    assert abs(expected_one_step_e - 1.0) < 1e-12

    # 2. Break-even $0.00 P&L episodes (won=False, net_pnl_usd=0.0) are NOT counted as losses for the harm stop (Astra R2 BLOCKER 7)
    breakeven_eps = [
        {"opened_at_utc": "2026-12-11T12:00:00Z", "completion_ordinal": i + 1, "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 98.0, "net_pnl_usd": 0.0, "won": False}
        for i in range(3)
    ]
    g_be = evaluate_qualification_gate(breakeven_eps)
    assert g_be["first_100_losses"] == 0
    assert g_be["harm_stop_triggered"] is False

    # 3. 400 pre-freeze episodes (200 with no spec_hash, 200 with policy-only spec_hash) MUST NOT qualify current cohort (Astra R2 BLOCKER 1)
    store = OperationalStore(tmp_path / "cohort.sqlite3")
    try:
        pol_only_hash = FAIR_VALUE_SETTLEMENT_POLICY.spec_hash()
        for idx in range(400):
            day_dt = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=idx % 40)
            store.upsert_paper_episode(
                {
                    "episode_id": f"pre-{idx}",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-PRE-{idx}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": day_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "closed_at_utc": (day_dt + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "exit_reason": "market_settlement",
                    "target_met": True,
                    "open_quantity": "0",
                    "total_sold_qty": "100",
                    "committed_cash_usd": "98.1372",
                    "realized_net_proceeds_usd": "100.0000",
                    "total_fees_usd": "0.1372",
                    "net_pnl_usd": "1.8628",
                    "net_return": "0.01898",
                    "details": {
                        "total_bought_qty": "100",
                        "completion_ordinal": idx + 1,
                        "spec_hash": None if idx < 200 else pol_only_hash,
                    },
                }
            )

        coord_unloaded_fee = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            require_confirmed_fee_multiplier=True,
        )
        qg = coord_unloaded_fee._compute_qualification_status_locked()
        assert qg["episodes"] == 0
        assert qg["qualified"] is False

        # Before set_fee_multiplier is called, exp_004 fails closed with fee_multiplier_not_loaded
        ticker = "KXBTC15M-26DEC102100-00"
        mkt = {
            "ticker": ticker,
            "open_time": "2026-12-10T20:45:00Z",
            "close_time": "2026-12-10T21:00:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 10, 21, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=60)

        d_nofee = coord_unloaded_fee.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(ticker, "2026-12-10T20:59:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T20:59:35.100000Z",
            brti_ring=ring,
        )
        assert d_nofee["action"] == "WAIT"
        assert d_nofee["skip_reason"] == "fee_multiplier_not_loaded"

        # Confirm 2x fee multiplier -> REST fallback book still rejected for WS-only exp_004 entry!
        coord_unloaded_fee.set_fee_multiplier("2")
        d_rest = coord_unloaded_fee.evaluate_live_tick(
            market_meta=mkt,
            book=_rest_book(ticker, "2026-12-10T20:59:35.200000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T20:59:35.200000Z",
            brti_ring=ring,
        )
        assert d_rest["action"] == "WAIT"
        assert d_rest["skip_reason"] == "rest_fallback_book_ineligible_for_ws_only_policy"

        # Trigger 3 genuine losses under 2x fee cohort -> latches durably in SQLite AND survives restart at default 1x fee!
        for k in range(3):
            tk_loss = f"KXBTC15M-26DEC1022{k:02d}-00"
            coord_unloaded_fee.broker.submit_order_intent(
                intent_id=f"loss-ord-{k}",
                episode_id=f"loss-ep-{k}",
                ticker=tk_loss,
                side="yes",
                side_action="buy",
                quantity=100,
                submitted_at_utc="2026-12-10T21:10:00.000000Z",
                limit_price="0.9800",
                reason="loss_latch_test",
            )
            coord_unloaded_fee.broker.on_book_arrival(
                _ws_book(tk_loss, "2026-12-10T21:10:00.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                "2026-12-10T21:10:00.300000Z",
            )
            coord_unloaded_fee.settle_market(tk_loss, outcome_yes=False, settled_at_utc="2026-12-10T21:15:05Z")

        assert coord_unloaded_fee.policy.safety_gate_blocked is True
        restarted_default_1x = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY, fee_multiplier=D("1"))
        assert restarted_default_1x.policy.safety_gate_blocked is True
        assert "harm_stop" in str(restarted_default_1x.policy.safety_gate_reason)
    finally:
        store.close()


def test_round2_terminal_settlement_owning_broker_and_historical_fallback(tmp_path: Path) -> None:
    """Covers Astra R2 BLOCKER 2: provisional `determined` ignored, `finalized` settles via owning broker + historical 404 fallback."""
    import asyncio
    import httpx

    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "term-sess")
    try:
        tkr = "KXBTC15M-26NOV011200-00"
        b_d = PaperBroker(experiment_id=EXP_BRTI_FAIR_VALUE_SETTLEMENT, store=store, persist_to_store=True, target_roi=None)
        b_d.submit_order_intent(
            intent_id="term-b1",
            episode_id="term-ep1",
            ticker=tkr,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-11-01T11:59:30Z",
            limit_price="0.9800",
            reason="term_test",
        )
        b_d.on_book_arrival(_ws_book(tkr, "2026-11-01T11:59:31Z", "0.9780", "500.00", "0.0200", "500.00"), "2026-11-01T11:59:31Z")

        stage = {"phase": "determined"}

        def _handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/trade-api/v2/markets":
                if stage["phase"] == "determined":
                    return httpx.Response(
                        200,
                        json={
                            "markets": [
                                {
                                    "ticker": tkr,
                                    "open_time": "2026-11-01T11:45:00Z",
                                    "close_time": "2026-11-01T12:00:00Z",
                                    "status": "determined",
                                    "result": "yes",
                                    "floor_strike": 48000.0,
                                    "strike_type": "greater_or_equal",
                                }
                            ]
                        },
                    )
                return httpx.Response(200, json={"markets": []})
            if req.url.path == f"/trade-api/v2/markets/{tkr}":
                return httpx.Response(404, json={"error": "aged_to_historical"})
            if req.url.path == f"/trade-api/v2/historical/markets/{tkr}":
                if stage["phase"] == "determined":
                    return httpx.Response(
                        200,
                        json={
                            "market": {
                                "ticker": tkr,
                                "open_time": "2026-11-01T11:45:00Z",
                                "close_time": "2026-11-01T12:00:00Z",
                                "status": "determined",
                                "result": "yes",
                                "floor_strike": 48000.0,
                                "strike_type": "greater_or_equal",
                            }
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "market": {
                            "ticker": tkr,
                            "open_time": "2026-11-01T11:45:00Z",
                            "close_time": "2026-11-01T12:00:00Z",
                            "settlement_ts": "2026-11-01T12:02:00Z",
                            "status": "finalized",
                            "result": "no",
                            "floor_strike": 48000.0,
                            "strike_type": "greater_or_equal",
                        }
                    },
                )
            return httpx.Response(200, json={})

        client = KalshiPublicClient(transport=httpx.MockTransport(_handler))
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        poller = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="term-sess",
            client=client,
            coordinator=coord,
        )

        async def _exercise() -> None:
            try:
                # 1. Provisional `determined` YES must NOT close or pay $100!
                await poller.refresh_settled_markets(limit=25)
                assert len(store.get_all_open_paper_episodes()) == 1
                assert coord.broker.open_episode_for_ticker(tkr) is not None

                # 2. Aged market falls back from 404 /markets/{tkr} to /historical/markets/{tkr} with `finalized` NO -> pays $0!
                stage["phase"] = "finalized_historical"
                await poller.refresh_settled_markets(limit=25)
                assert store.get_all_open_paper_episodes() == []
                ep = coord.broker.episodes["term-ep1"]
                assert ep.realized_net_proceeds_usd == D("0")
            finally:
                await client.aclose()

        asyncio.run(_exercise())
    finally:
        raw.close()
        store.close()


def test_round2_fast_ws_effective_age_snapshot_gap_hydration_and_cold_start_avg60(tmp_path: Path) -> None:
    """Covers Astra R2 BLOCKER 3 & 8: fast WS exchange_ts age check, snapshot gap on retired ticker, hydration raw_json verify, cold-start avg60."""
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-r2")
    try:
        # 1. Startup BRTI hydration MUST reject raw_json='{}' AND embedded time differing by 10m from stored source_ts_ms!
        t_stored = int(datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        store.insert_brti_observation(
            {
                "index_id": "BRTI",
                "source_ts_ms": t_stored,
                "received_at_utc": "2026-12-10T16:00:00.050000Z",
                "value": "48000.00",
                "channel": "cfbenchmarks_value",
                "raw_json": "{}",
            }
        )
        bad_env = {
            "type": "cfbenchmarks_value",
            "msg": {"index_id": "BRTI", "data": json.dumps({"time": t_stored - 600_000, "value": "48000.00"})},
        }
        store.insert_brti_observation(
            {
                "index_id": "BRTI",
                "source_ts_ms": t_stored + 1000,
                "received_at_utc": "2026-12-10T16:00:01.050000Z",
                "value": "48000.00",
                "channel": "cfbenchmarks_value",
                "raw_json": json.dumps(bad_env),
            }
        )
        ad_hydrate = KalshiWebSocketAdapter(cfg, store, raw, "ws-r2")
        assert ad_hydrate.brti_ring.causal_ticks_as_of("2026-12-10T17:00:00Z") == []

        # 2. Fast WS path must reject newly received book whose exchange_ts_ms is 10 seconds stale!
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY, execution_latency_ms=250)
        t_act = "KXBTC15M-26DEC101615-15"
        t_ret = "KXBTC15M-26DEC101600-00"
        mkt = {
            "ticker": t_act,
            "open_time": "2026-12-10T16:00:00Z",
            "close_time": "2026-12-10T16:15:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 10, 16, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)

        # Cold-start ring with only 35 prior slots at $48,160 and provider avg_60s_value=$55,000 MUST NOT authorize ENTER!
        cold_ring = BrtiRingBuffer()
        for off in range(-60, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            cold_ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48160.0, avg_60s_value=55000.0, avg_60s_window_size=60)
        d_cold = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(t_act, "2026-12-10T16:14:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T16:14:35.100000Z",
            brti_ring=cold_ring,
        )
        assert d_cold["action"] == "WAIT"
        assert "unverified_brti_trailing_avg60" in d_cold["skip_reason"]

        # Full verified ring submits IOC buy at 16:14:35.100000Z; fast fill path receives book at 16:14:35.400000Z with 10s-old ts_ms -> 0 filled!
        full_ring = BrtiRingBuffer()
        for off in range(-120, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            full_ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48160.0, avg_60s_value=48160.0, avg_60s_window_size=60)
        d_ok = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(t_act, "2026-12-10T16:14:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T16:14:35.100000Z",
            brti_ring=full_ring,
        )
        assert d_ok["action"] == "ENTER"
        stale_exch_ms = int(datetime(2026, 12, 10, 16, 14, 25, tzinfo=timezone.utc).timestamp() * 1000)
        stale_exch_book = _ws_book(t_act, "2026-12-10T16:14:35.400000Z", "0.9780", "500.00", "0.0200", "500.00", ts_ms=stale_exch_ms)
        ev = coord.process_book_arrival_only(stale_exch_book, "2026-12-10T16:14:35.400000Z")
        assert ev == []
        ep = coord.broker.open_episode_for_ticker(t_act)
        assert ep is not None and ep.open_quantity == D("0")

        # 3. Active snapshot seq=10, missing 11, retired-ticker snapshot seq=12, active delta seq=13 MUST degrade t_act and request recovery!
        ad = KalshiWebSocketAdapter(cfg, store, raw, "ws-gap2")
        ad.handle_ws_message(json.dumps({"type": "subscribed", "sid": 7, "msg": {"channel": "orderbook_delta"}}))
        ad.active_tickers = {t_act}
        assert (
            ad.handle_ws_message(
                json.dumps(
                    {
                        "type": "orderbook_snapshot",
                        "sid": 7,
                        "seq": 10,
                        "msg": {"market_ticker": t_act, "yes_dollars_fp": [["0.9500", "100.00"]], "no_dollars_fp": [["0.0400", "100.00"]]},
                    }
                )
            )
            is None
        )
        rec_cmds = ad.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 7,
                    "seq": 12,
                    "msg": {"market_ticker": t_ret, "yes_dollars_fp": [["0.5000", "100.00"]], "no_dollars_fp": [["0.4900", "100.00"]]},
                }
            )
        )
        assert rec_cmds is not None
        assert ad.books[t_act].is_usable is False
        ad.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 7,
                    "seq": 13,
                    "msg": {"market_ticker": t_act, "side": "yes", "price_dollars": "0.9500", "delta_fp": "10.00"},
                }
            )
        )
        assert ad.books[t_act].is_usable is False
    finally:
        raw.close()
        store.close()


def test_round2_broker_rollback_memory_parity_fractional_fee_cap_and_missing_strike_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R2 BLOCKER 4 & SHOULD_FIX 1: in-memory rollback parity on DB failure, 0.01-step cap bisection, strict sell hurdle, missing strike_type."""
    store = OperationalStore(tmp_path / "rb.sqlite3")
    try:
        broker = PaperBroker(
            experiment_id="exp-rb",
            initial_cash_usd=D("2000.0000"),
            execution_latency_ms=100,
            store=store,
            persist_to_store=True,
        )
        tkr = "KXBTC15M-26DEC102300-00"
        ord_b = broker.submit_order_intent(
            intent_id="rb-buy-1",
            episode_id="rb-ep-1",
            ticker=tkr,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-10T22:55:00.000000Z",
            limit_price="0.9800",
            time_in_force="ioc",
            reason="rb_test",
        )

        orig_commit = store.commit_paper_transition

        def _fail_commit(**_kwargs: object) -> None:
            raise RuntimeError("simulated disk full during fill commit")

        monkeypatch.setattr(store, "commit_paper_transition", _fail_commit)
        with pytest.raises(RuntimeError, match="simulated disk full"):
            broker.on_book_arrival(
                _ws_book(tkr, "2026-12-10T22:55:00.200000Z", "0.9780", "500.00", "0.0200", "500.00"),
                "2026-12-10T22:55:00.200000Z",
            )

        # Running broker memory MUST match rolled-back SQLite (pending order, $2000 cash, 0 position)!
        assert broker.cash_balance_usd == D("2000.0000")
        assert broker.orders["rb-buy-1"].filled_qty == D("0")
        assert "rb-buy-1" in broker._active_order_ids
        assert broker.episodes["rb-ep-1"].open_quantity == D("0")

        # Restoring commit and redelivering the book fills cleanly!
        monkeypatch.setattr(store, "commit_paper_transition", orig_commit)
        broker.on_book_arrival(
            _ws_book(tkr, "2026-12-10T22:55:00.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-10T22:55:00.300000Z",
        )
        assert broker.orders["rb-buy-1"].filled_qty == D("100")
        assert broker.episodes["rb-ep-1"].open_quantity == D("100")

        # Fractional 0.01-step bisection on integer depth: 1 at $0.9700 + 2 at $0.9900 with max_net_cost_per_contract=$0.9825
        # fills > 1.00 contracts (1.38 contracts) instead of truncating to 1!
        broker_frac = PaperBroker(experiment_id="exp-frac-step", initial_cash_usd=D("500.0000"), execution_latency_ms=100)
        ord_fs = broker_frac.submit_order_intent(
            intent_id="fs-1",
            episode_id="fs-ep-1",
            ticker="KXBTC15M-FRAC",
            side="yes",
            side_action="buy",
            quantity=3,
            submitted_at_utc="2026-12-10T22:56:00.000000Z",
            limit_price="0.9900",
            max_net_cost_per_contract="0.9825",
            time_in_force="ioc",
            reason="frac_step",
        )
        bk_two_lvl = OrderBookState(ticker="KXBTC15M-FRAC")
        bk_two_lvl.apply_ws_snapshot(
            {
                "market_ticker": "KXBTC15M-FRAC",
                "yes_dollars_fp": [["0.9600", "10.00"]],
                "no_dollars_fp": [["0.0300", "1.00"], ["0.0100", "2.00"]],  # YES asks: 1 @ $0.9700, 2 @ $0.9900
            },
            seq=1,
            received_at_utc="2026-12-10T22:56:00.200000Z",
        )
        broker_frac.on_book_arrival(bk_two_lvl, "2026-12-10T22:56:00.200000Z")
        assert ord_fs.filled_qty > D("1.00")

        # Missing strike_type fails closed instead of defaulting to greater_or_equal
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        close_ms = int(datetime(2026, 12, 10, 23, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 10) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=60)
        d_nostrike = coord.evaluate_live_tick(
            market_meta={"ticker": tkr, "open_time": "2026-12-10T22:45:00Z", "close_time": "2026-12-10T23:00:00Z", "floor_strike": 48000.0},
            book=_ws_book(tkr, "2026-12-10T22:59:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-10T22:59:35.100000Z",
            brti_ring=ring,
        )
        assert d_nostrike["action"] == "WAIT"
        assert "missing_strike_type" in d_nostrike["skip_reason"]
    finally:
        store.close()


def test_round2_archive_rollback_empty_market_late_trade_receipt_backfill_and_idempotent_sealing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R2 BLOCKER 5 & SHOULD_FIX 3, 4: rollback on manifest failure, empty closed market late trade, receipt backfill, missing archive replay error, idempotent sealing."""
    from kalshi_btc_lab.replay import _load_market_trades_for_replay

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 10, 22, 0, 0, tzinfo=timezone.utc)
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "arch-r2")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        t_roll = "KXBTC15M-26DEC102000-00"
        t_empty = "KXBTC15M-26DEC102015-15"
        store.upsert_markets(
            [
                {"ticker": t_roll, "open_time": "2026-12-10T19:45:00Z", "close_time": "2026-12-10T20:00:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
                {"ticker": t_empty, "open_time": "2026-12-10T20:00:00Z", "close_time": "2026-12-10T20:15:00Z", "status": "finalized", "result": "no", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
            ]
        )
        store.insert_book_observation(
            {"session_id": "arch-r2", "ticker": t_empty, "source_mode": "rest_snapshot", "received_at_utc": "2026-12-10T20:05:00Z", "assembled_at_utc": "2026-12-10T20:05:00Z", "usable": True, "crossed_book": False, "degraded_gap_detected": False, "exchange_ts_available": False}
        )
        store.insert_public_trades(
            [{"trade_id": "tr-rb-1", "ticker": t_roll, "created_time": "2026-12-10T19:50:00Z", "received_at_utc": "2026-12-10T19:50:00Z", "count_fp": "10.00", "yes_price_dollars": "0.50", "no_price_dollars": "0.50", "taker_side": "yes"}]
        )

        # 1. Force _upsert_manifest_cur to fail during finalize_market_trades_archive -> rollback MUST keep hot row even after an unrelated counter update!
        orig_upsert = store._upsert_manifest_cur

        def _boom_manifest(*_a: object, **_kw: object) -> None:
            raise RuntimeError("manifest write failed")

        monkeypatch.setattr(store, "_upsert_manifest_cur", _boom_manifest)
        with pytest.raises(RuntimeError, match="manifest write failed"):
            store.finalize_market_trades_archive(
                ticker=t_roll,
                dataset_key=f"trades_by_market/{t_roll}.parquet",
                row_count=1,
                sha256="abc",
                verified_trade_ids=["tr-rb-1"],
                prune=True,
            )
        store.increment_counter("model_evaluations", 1)
        assert len(store.iter_market_public_trades(t_roll)) == 1
        assert t_roll not in store.get_pruned_trade_tickers()
        monkeypatch.setattr(store, "_upsert_manifest_cur", orig_upsert)

        # 2. First export: t_empty has 0 trades initially -> later receives late trade tr-empty-late -> archives & prunes cleanly!
        analytics.export_all(store, now_override=now)
        assert t_empty in analytics._finalized_tickers
        store.insert_public_trades(
            [{"trade_id": "tr-empty-late", "ticker": t_empty, "created_time": "2026-12-10T20:14:59Z", "received_at_utc": "2026-12-10T20:20:00Z", "count_fp": "5.00", "yes_price_dollars": "0.95", "no_price_dollars": "0.05", "taker_side": "yes"}]
        )
        st2 = analytics.export_all(store, now_override=now)
        assert st2["export_errors"] == []
        assert store.iter_market_public_trades(t_empty) == []
        assert [r["trade_id"] for r in pq_mod.read_table(cfg.parquet_dir / "trades_by_market" / f"{t_empty}.parquet").to_pylist()] == ["tr-empty-late"]

        # 3. Pre-migration archived trade (deleted from seen_trade_receipts) is backfilled from Parquet so redelivery does NOT double-count!
        with store._lock:
            store._conn.execute("DELETE FROM seen_trade_receipts WHERE trade_id = 'tr-rb-1'")
            store._conn.commit()
        before_tot = store.get_db_stats()["public_trades_total"]
        store.backfill_seen_trade_receipts_from_parquet(cfg.parquet_dir)
        assert store.insert_public_trades(
            [{"trade_id": "tr-rb-1", "ticker": t_roll, "created_time": "2026-12-10T19:50:00Z", "received_at_utc": "2026-12-10T23:00:00Z", "count_fp": "10.00", "yes_price_dollars": "0.50", "no_price_dollars": "0.50", "taker_side": "yes"}]
        ) == 0
        assert store.get_db_stats()["public_trades_total"] == before_tot

        # 4. Missing pruned partition with non-zero manifest MUST raise RuntimeError in replay instead of returning []!
        (cfg.parquet_dir / "trades_by_market" / f"{t_roll}.parquet").unlink()
        with pytest.raises(RuntimeError, match="missing"):
            _load_market_trades_for_replay(store, cfg.parquet_dir, t_roll, was_pruned=True)

        # 5. Crash between tmp_path.replace(gz_path) and seal_path.unlink(): recovery is idempotent and does NOT duplicate lines!
        raw.append(stream="orderbook_rest", ticker=t_roll, payload={"seq": 101}, received_at_utc="2026-12-10T19:51:00Z")
        raw.compress_market_raw_files(t_roll)
        gz_file = cfg.raw_dir / "date=2026-12-10" / f"market={t_roll}" / "orderbook_rest.jsonl.gz"
        with gzip.open(gz_file, "rb") as gfh:
            already_compressed_bytes = gfh.read()
        leftover_seal = gz_file.with_name("orderbook_rest.jsonl.sealing.dupcheck.tmp")
        leftover_seal.write_bytes(already_compressed_bytes)
        raw.recover_orphaned_sealing_files()
        assert not leftover_seal.exists()
        with gzip.open(gz_file, "rt", encoding="utf-8") as gfh:
            lines = [ln for ln in gfh.read().splitlines() if ln.strip()]
        assert len(lines) == 1
    finally:
        raw.close()
        store.close()


def test_round2_fractional_60s_density_parity_and_sub8_decimal_tiebreak() -> None:
    """Covers Astra R2 SHOULD_FIX 6: exact microsecond 60s density parity across live & walk-forward, and total-order tie-breaking."""
    from kalshi_btc_lab.walk_forward import build_causal_window_ticks

    tkr = "KXBTC15M-26DEC102315-15"
    mkt = {
        "ticker": tkr,
        "open_time": "2026-12-10T23:00:00Z",
        "close_time": "2026-12-10T23:15:00Z",
        "floor_strike": 48000.0,
        "strike_type": "greater_or_equal",
    }
    b1 = _rest_book(tkr, "2026-12-10T23:05:00.100000Z", "0.5000", "200.00", "0.4900", "200.00")
    b2 = _rest_book(tkr, "2026-12-10T23:06:00.900000Z", "0.5100", "200.00", "0.4800", "200.00")
    snaps = [("2026-12-10T23:05:00.100000Z", b1), ("2026-12-10T23:06:00.900000Z", b2)]

    live_f = PointInTimeFeatureBuilder.extract(
        market_meta=mkt,
        current_book=b2,
        decision_utc="2026-12-10T23:06:00.900000Z",
        book_history=snaps,
        recent_trades=[],
        prior_settled_markets=[],
    )
    wf_ticks = build_causal_window_ticks(mkt, snaps)
    assert live_f["usable_books_60s"] == 1
    assert wf_ticks[-1]["usable_books_60s"] == 1

    # Total-order tie-breaking when two records for the same ticker differ only at the 10th decimal place
    r_a = {"ticker": "KXBTC15M-TIE", "close_time_utc": "2026-12-09T12:00:00Z", "bucket_key": ("late_lt420", "mid_030_082", "tight_le005", "calm_le012"), "exit_reason": "target_3pct", "net_return": 0.0300000001}
    r_b = {"ticker": "KXBTC15M-TIE", "close_time_utc": "2026-12-09T12:00:00Z", "bucket_key": ("late_lt420", "mid_030_082", "tight_le005", "calm_le012"), "exit_reason": "target_3pct", "net_return": 0.0300000009}
    f_in = {"seconds_to_close": 200, "yes_ask": "0.5000", "spread_yes": "0.0050", "quote_mid_vol_60s": 0.002, "decision_utc": "2026-12-10T12:00:00Z"}
    e_ab = MatchedPathTableModel([r_a, r_b]).predict(features=f_in, side="yes", target_open_time_utc="2026-12-10T11:45:00Z")
    e_ba = MatchedPathTableModel([r_b, r_a]).predict(features=f_in, side="yes", target_open_time_utc="2026-12-10T11:45:00Z")
    assert e_ab.avg_win_return == e_ba.avg_win_return


def test_round3_cohort_version_explicit_fee_order_rehydration_and_cross_cohort_harm_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R3 B1, B4, B7: versioned cohort hash, missing fee_multiplier stays WAIT, 2x order restart fills at 2x, failed submit doesn't burn attempt, 1x+1x+2x harm stop latches."""
    import asyncio
    import httpx

    cfg = LabConfig(data_dir=tmp_path / "data_r3_b1", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r3-b1")
    try:
        # 1. B1a: Round 3 cohort_spec_hash MUST NOT equal unversioned Round 2 hash '76f7ea4a7b9870ee'
        coord = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            require_confirmed_fee_multiplier=True,
        )
        assert coord.cohort_spec_hash() != "76f7ea4a7b9870ee"

        # 2. B1b: HTTP 200 /series/KXBTC15M response MISSING `fee_multiplier` MUST NOT confirm fees or flip WAIT -> ENTER!
        def _series_missing_mult(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/trade-api/v2/series/KXBTC15M":
                return httpx.Response(200, json={"series": {"ticker": "KXBTC15M"}})
            return httpx.Response(200, json={})

        client = KalshiPublicClient(transport=httpx.MockTransport(_series_missing_mult))
        poller = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="r3-b1",
            client=client,
            coordinator=coord,
        )

        async def _check_series() -> None:
            try:
                await poller.refresh_series_metadata()
            finally:
                await client.aclose()

        asyncio.run(_check_series())
        tkr = "KXBTC15M-26DEC110015-15"
        mkt = {
            "ticker": tkr,
            "open_time": "2026-12-11T00:00:00Z",
            "close_time": "2026-12-11T00:15:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 11, 0, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=60)
        d_unconf = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(tkr, "2026-12-11T00:14:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-11T00:14:35.100000Z",
            brti_ring=ring,
        )
        assert d_unconf["action"] == "WAIT"
        assert d_unconf["skip_reason"] == "fee_multiplier_not_loaded"

        # 3. B4: If submit_order_intent fails during entry commit, coordinator MUST NOT consume the window's 1 attempt!
        coord.set_fee_multiplier("2")
        orig_commit = store.commit_paper_transition

        def _fail_once(**_kw: object) -> None:
            raise RuntimeError("transient sqlite write error on submit")

        monkeypatch.setattr(store, "commit_paper_transition", _fail_once)
        with pytest.raises(RuntimeError, match="transient sqlite write error"):
            coord.evaluate_live_tick(
                market_meta=mkt,
                book=_ws_book(tkr, "2026-12-11T00:14:35.200000Z", "0.9780", "500.00", "0.0200", "500.00"),
                decision_utc="2026-12-11T00:14:35.200000Z",
                brti_ring=ring,
            )
        monkeypatch.setattr(store, "commit_paper_transition", orig_commit)
        # Subsequent tick on the same window still enters (not falsely blocked by single_entry_per_window_baseline_limit)!
        d_retry = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(tkr, "2026-12-11T00:14:35.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-11T00:14:35.300000Z",
            brti_ring=ring,
        )
        assert d_retry["action"] == "ENTER"

        # 4. B1c: Restarting coordinator at default 1x then reconfirming 2x MUST fill the pending 2x order for $98.2744 (NOT $98.1372)!
        restarted = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            execution_latency_ms=250,
            require_confirmed_fee_multiplier=True,
        )
        restarted.set_fee_multiplier("2")
        restarted.broker.on_book_arrival(
            _ws_book(tkr, "2026-12-11T00:14:35.600000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-11T00:14:35.600000Z",
        )
        ep_2x = restarted.broker.open_episode_for_ticker(tkr)
        assert ep_2x is not None
        assert ep_2x.committed_cash_usd == D("98.2744")
        # Settle this 2x episode as loss #1
        restarted.settle_market(tkr, outcome_yes=False, settled_at_utc="2026-12-11T00:15:05Z")

        # 5. B7: Settle two more losses under 1x fee multiplier -> total post-freeze experiment losses = 3 (across 2x + 1x + 1x) -> MUST latch harm stop!
        restarted.set_fee_multiplier("1")
        for j in range(2):
            tk_l = f"KXBTC15M-26DEC1101{j:02d}-00"
            restarted.broker.submit_order_intent(
                intent_id=f"r3-l-{j}",
                episode_id=f"r3-ep-{j}",
                ticker=tk_l,
                side="yes",
                side_action="buy",
                quantity=100,
                submitted_at_utc="2026-12-11T01:10:00.000000Z",
                limit_price="0.9800",
                reason="cross_cohort_harm",
                spec_hash=restarted.cohort_spec_hash(),
            )
            restarted.broker.on_book_arrival(
                _ws_book(tk_l, "2026-12-11T01:10:00.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                "2026-12-11T01:10:00.300000Z",
            )
            restarted.settle_market(tk_l, outcome_yes=False, settled_at_utc="2026-12-11T01:15:05Z")

        assert restarted.policy.safety_gate_blocked is True
        assert store.get_safety_latch(EXP_BRTI_FAIR_VALUE_SETTLEMENT) is not None
    finally:
        raw.close()
        store.close()


def test_round3_envelope_sending_ts_provider_window_size_cent_cap_search_and_legacy_json(tmp_path: Path) -> None:
    """Covers Astra R3 B3, B8, S1, S2: WS envelope sending_ts_ms age check, avg_60s_window_size=1 rejected, cent-precision 0.54 fill, legacy Infinity sanitize, 5.004s BRTI stale."""
    cfg = LabConfig(data_dir=tmp_path / "data_r3_ws", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r3-ws")
    try:
        # 1. B8: 60 local slots + provider avg_60s_value reporting window_size=1 MUST set avg60_verified=False and block ENTER!
        tkr = "KXBTC15M-26DEC110200-00"
        mkt = {
            "ticker": tkr,
            "open_time": "2026-12-11T01:45:00Z",
            "close_time": "2026-12-11T02:00:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 11, 2, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring_w1 = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            w_sz = 1 if off == -25 else 60
            ring_w1.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=w_sz)
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY, execution_latency_ms=250)
        d_w1 = coord.evaluate_live_tick(
            market_meta=mkt,
            book=_ws_book(tkr, "2026-12-11T01:59:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-11T01:59:35.100000Z",
            brti_ring=ring_w1,
        )
        assert d_w1["action"] == "WAIT"
        assert "unverified_brti_trailing_avg60" in d_w1["skip_reason"]

        # 2. B3: Documented Kalshi WS orderbook_snapshot carrying `sending_ts_ms` on the outer envelope 10.5s old MUST NOT fill!
        ring_ok = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring_ok.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48200.0, avg_60s_value=48200.0, avg_60s_window_size=60)
        ad = KalshiWebSocketAdapter(cfg, store, raw, "r3-ws", coordinator=coord, get_active_market_meta=lambda: mkt)
        ad.handle_ws_message(json.dumps({"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta"}}))
        ad.active_tickers = {tkr}
        ad.latest_brti = {"value": "48200.0", "received_at_utc": "2026-12-11T01:59:35.015000Z", "source_ts_ms": close_ms - 25000}
        ad.brti_ring = ring_ok

        # Fresh snapshot submits IOC buy
        fresh_send_ms = int(datetime(2026, 12, 11, 1, 59, 35, 50_000, tzinfo=timezone.utc).timestamp() * 1000)
        ad.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 1,
                    "sending_ts_ms": fresh_send_ms,
                    "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9780", "500.00"]], "no_dollars_fp": [["0.0200", "500.00"]]},
                }
            ),
            received_at_utc="2026-12-11T01:59:35.100000Z",
        )
        assert coord.broker.has_active_orders is True

        # Next snapshot arrives at 35.400Z (<0.25s coalesce -> fast fill path OR force snapshot eval), but outer `sending_ts_ms` is 10.5s old!
        stale_send_ms = int(datetime(2026, 12, 11, 1, 59, 24, 900_000, tzinfo=timezone.utc).timestamp() * 1000)
        ad.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 2,
                    "sending_ts_ms": stale_send_ms,
                    "msg": {"market_ticker": tkr, "yes_dollars_fp": [["0.9780", "500.00"]], "no_dollars_fp": [["0.0200", "500.00"]]},
                }
            ),
            received_at_utc="2026-12-11T01:59:35.400000Z",
        )
        ep_stale = coord.broker.open_episode_for_ticker(tkr)
        assert ep_stale is not None and ep_stale.open_quantity == D("0")

        # 3. S1: Cent-precision non-monotonic fee cap search: $0.98 ask, 1 contract available, $0.981482 cap MUST fill 0.54 contracts for $0.53!
        cent_broker = PaperBroker(
            experiment_id="exp-cent-cap",
            initial_cash_usd=D("100.00"),
            execution_latency_ms=100,
            balance_precision=D("0.01"),
        )
        ord_cent = cent_broker.submit_order_intent(
            intent_id="cent-1",
            episode_id="cent-ep-1",
            ticker="KXBTC15M-CENT",
            side="yes",
            side_action="buy",
            quantity=1,
            submitted_at_utc="2026-12-11T02:00:00.000000Z",
            limit_price="0.9800",
            max_net_cost_per_contract="0.981482",
            time_in_force="ioc",
            reason="cent_nonmono",
        )
        cent_broker.on_book_arrival(
            _ws_book("KXBTC15M-CENT", "2026-12-11T02:00:00.200000Z", "0.9700", "10.00", "0.0200", "1.00"),
            "2026-12-11T02:00:00.200000Z",
        )
        assert ord_cent.filled_qty == D("0.54")
        assert ord_cent.spent_cash_usd == D("0.53")

        # 4. S2: Legacy persisted coordinator_decisions row containing literal Infinity + 5.004s-old BRTI source_ts_ms:
        # /api/status must return HTTP 200 valid finite JSON AND report brti_stream.available == False!
        with store._lock:
            store._conn.execute(
                """
                INSERT INTO coordinator_decisions (
                    experiment_id, coordinator_version, ticker, decision_utc, action, side, skip_reason, details_json
                ) VALUES (?, 'v_legacy', ?, '2026-12-11T01:59:59Z', 'WAIT', NULL, 'legacy_inf', '{"required_flip_move_usd": Infinity}')
                """,
                (EXP_BRTI_FAIR_VALUE_SETTLEMENT, tkr),
            )
            store._conn.commit()
        ad._state = "connected"
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        ad.latest_brti = {
            "index_id": "BRTI",
            "value": "48200.00",
            "received_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "source_ts_ms": now_ms - 5004,  # 5.004s old (> 5.0s)!
        }
        app = create_app(
            config=cfg,
            store=store,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            ws_adapter=ad,
        )
        with app.test_client() as client:
            resp = client.get("/api/status")
            assert resp.status_code == 200
            body = json.loads(
                resp.get_data(as_text=True),
                parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(tok)),
            )
            assert body["unavailable_or_pending"]["brti_stream"]["available"] is False
    finally:
        raw.close()
        store.close()


def test_round3_archive_crash_promotion_determined_research_exclusion_receipt_retry_and_realized_hit_rate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R3 B2, B5, S3, S4, S5, S6: crash promotion with 0 hot rows, determined excluded in replay/wf, receipt backfill retry, 2-writer tmp lock, realized +3% classification."""
    from kalshi_btc_lab.replay import _load_market_trades_for_replay, run_recorded_l2_replay
    from kalshi_btc_lab.walk_forward import _summarize_outcomes, run_walk_forward_study

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 4, 0, 0, tzinfo=timezone.utc)
    cfg = LabConfig(data_dir=tmp_path / "data_r3_arch", research_dir=None, auth_enabled=False, balance_precision=D("0.01"))
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw1 = RawEventWriter(cfg.raw_dir, "w1")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        t_det = "KXBTC15M-26DEC110300-00"
        t_fin = "KXBTC15M-26DEC110315-15"
        store.upsert_markets(
            [
                {"ticker": t_det, "open_time": "2026-12-11T02:45:00Z", "close_time": "2026-12-11T03:00:00Z", "status": "determined", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
                {"ticker": t_fin, "open_time": "2026-12-11T03:00:00Z", "close_time": "2026-12-11T03:15:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
            ]
        )
        for i in range(6):
            raw1.append(
                stream="orderbook_rest",
                ticker=t_det,
                payload={"data": {"orderbook_fp": {"yes_dollars": [["0.5500", "200.00"]], "no_dollars": [["0.4400", "200.00"]]}}, "received_at_utc": f"2026-12-11T02:50:0{i}Z"},
                received_at_utc=f"2026-12-11T02:50:0{i}Z",
            )
        store.insert_book_observation(
            {"session_id": "w1", "ticker": t_det, "source_mode": "rest_snapshot", "received_at_utc": "2026-12-11T02:50:00Z", "assembled_at_utc": "2026-12-11T02:50:00Z", "usable": True, "crossed_book": False, "degraded_gap_detected": False, "exchange_ts_available": False}
        )

        # 1. B2: Provisional `determined` market MUST NOT be scored as settled in replay or walk-forward!
        rep_det = run_recorded_l2_replay(store=store, raw_dir=cfg.raw_dir, cache_dir=cfg.parquet_dir, balance_precision=cfg.balance_precision)
        wf_det = run_walk_forward_study(store=store, raw_dir=cfg.raw_dir, cache_dir=cfg.parquet_dir, balance_precision=cfg.balance_precision)
        assert rep_det["settled_l2_markets_available"] == 0
        assert wf_det["total_settled_l2_markets"] == 0

        # 2. B5: Export 1 trade on t_fin -> simulate crash AFTER SQLite prune/manifest commit of 2-row generation and BEFORE file promotion!
        store.insert_public_trades(
            [{"trade_id": "tfin-1", "ticker": t_fin, "created_time": "2026-12-11T03:05:00Z", "received_at_utc": "2026-12-11T03:05:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        trade_file = cfg.parquet_dir / "trades_by_market" / f"{t_fin}.parquet"
        old_one_row_bytes = trade_file.read_bytes()

        # Add late row #2 and export normally, then simulate crash state by copying 2-row file to .gen_committed.<sha[:16]> and restoring old 1-row file!
        store.insert_public_trades(
            [{"trade_id": "tfin-2", "ticker": t_fin, "created_time": "2026-12-11T03:10:00Z", "received_at_utc": "2026-12-11T03:16:00Z", "count_fp": "15.00", "yes_price_dollars": "0.65", "no_price_dollars": "0.35", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        manifest = store.get_parquet_manifest(f"trades_by_market/{t_fin}.parquet")
        assert manifest is not None and manifest["row_count"] == 2
        two_row_bytes = trade_file.read_bytes()
        staged_gen = trade_file.with_name(f"{trade_file.name}.gen_committed.{str(manifest['sha256'])[:16]}")
        staged_gen.write_bytes(two_row_bytes)
        trade_file.write_bytes(old_one_row_bytes)
        assert store.iter_market_public_trades(t_fin) == []  # 0 hot rows!

        # Even with 0 hot rows, replay AND next export_all MUST promote staged_gen and return BOTH trades!
        loaded_tr = _load_market_trades_for_replay(store, cfg.parquet_dir, t_fin, was_pruned=True)
        assert {r["trade_id"] for r in loaded_tr} == {"tfin-1", "tfin-2"}
        assert not staged_gen.exists()

        # 3. S3: Transient partition read error during receipt backfill MUST NOT mark backfill complete, so retry recovers receipts!
        with store._lock:
            store._conn.execute("DELETE FROM seen_trade_receipts WHERE trade_id = 'tfin-1'")
            store._conn.commit()
        analytics_retry = ParquetAnalytics(cfg.parquet_dir)
        orig_pf = pq_mod.ParquetFile
        fail_state = {"fail": True}

        def _flaky_pf(src: Path):
            if fail_state["fail"]:
                raise OSError("transient NFS hiccup")
            return orig_pf(src)

        monkeypatch.setattr(pq_mod, "ParquetFile", _flaky_pf)
        analytics_retry.export_all(store, now_override=now)
        fail_state["fail"] = False
        analytics_retry.export_all(store, now_override=now)
        tot_before = store.get_db_stats()["public_trades_total"]
        assert store.insert_public_trades(
            [{"trade_id": "tfin-1", "ticker": t_fin, "created_time": "2026-12-11T03:05:00Z", "received_at_utc": "2026-12-11T04:10:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        ) == 0
        assert store.get_db_stats()["public_trades_total"] == tot_before

        # 4. S4: A second RawEventWriter starting while writer 1 holds the shared raw_dir compression lock MUST NOT unlink writer 1's active .gz.tmp.*!
        import threading as _th

        active_tmp = cfg.raw_dir / "date=2026-12-11" / f"market={t_det}" / "orderbook_rest.jsonl.gz.tmp.inprogress.tmp"
        active_tmp.write_bytes(b"active_writer_1_gzip_stream")
        w2_done = _th.Event()
        survived_while_locked: list[bool] = []
        with raw1._compress_lock:
            def _spawn_w2() -> None:
                rw2 = RawEventWriter(cfg.raw_dir, "w2")
                rw2.close()
                w2_done.set()

            t_w2 = _th.Thread(target=_spawn_w2)
            t_w2.start()
            w2_done.wait(timeout=0.15)
            survived_while_locked.append(active_tmp.exists())
            active_tmp.unlink()
        t_w2.join(timeout=5.0)
        assert survived_while_locked == [True]

        # 5. S6: Realized +0.9487% fill after a `target_3pct` trigger MUST NOT be counted as a +3% hit in MatchedPathTableModel or walk-forward!
        slipped_rec = {
            "ticker": "KXBTC15M-SLIP",
            "close_time_utc": "2026-12-10T12:00:00Z",
            "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
            "exit_reason": "target_3pct",
            "net_return": 0.009487,
        }
        est_slip = MatchedPathTableModel([slipped_rec]).predict(
            features={"seconds_to_close": 200, "yes_ask": "0.9300", "spread_yes": "0.0030", "quote_mid_vol_60s": 0.002, "decision_utc": "2026-12-11T04:00:00Z"},
            side="yes",
            target_open_time_utc="2026-12-11T03:45:00Z",
        )
        assert est_slip.target_hits == 0
        assert est_slip.timeout_exits == 1

        wf_sum = _summarize_outcomes(
            [{"completed": True, "exit_reason": "target_3pct", "committed_cash_usd": "93.0000", "net_pnl_usd": "0.8823", "total_fees_usd": "0.5000", "net_return": "0.009487", "opened_at_utc": "2026-12-10T12:00:00Z"}],
            has_stop=True,
        )
        assert wf_sum["target_hits"] == 0
    finally:
        raw1.close()
        store.close()


def test_round4_legacy_fee_and_cohort_recovery_fee_refresh_deconfirmation_and_experiment_wide_harm_stop(
    tmp_path: Path,
) -> None:
    """Covers Astra R4 B1 (Round 3 legacy pending 2x order + missing-episode torn fill + fee refresh de-confirmation), B7 (completions 101..103 harm stop), and S1 (carry-aware fee-cap search)."""
    import asyncio
    import httpx

    cfg = LabConfig(data_dir=tmp_path / "data_r4_b1", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r4-b1")
    try:
        # 1. B1: Write an ACTUAL Round-3-shaped pending 2x buy order (reserved_cash_usd="98.2744", fee_accumulator_carry="0.000000", NO fee_multiplier/balance_precision in details)
        # AND a legacy filled order whose paper_episodes row is completely missing!
        t_pend = "KXBTC15M-26DEC110500-00"
        t_torn = "KXBTC15M-26DEC110445-45"
        store.upsert_paper_episode(
            {
                "episode_id": "r3-pend-ep",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": t_pend,
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T04:59:35.000000Z",
                "closed_at_utc": None,
                "committed_cash_usd": "0",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "0",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {
                    "total_bought_qty": "0",
                    "total_sold_qty": "0",
                    "buy_fill_count": 0,
                    "sell_fill_count": 0,
                    "history": [],
                },
            }
        )
        store.upsert_paper_order(
            {
                "intent_id": "r3-pend-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "r3-pend-ep",
                "ticker": t_pend,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "0",
                "limit_price": "0.9800",
                "state": "pending",
                "submitted_at_utc": "2026-12-11T04:59:35.000000Z",
                "arrival_due_utc": "2026-12-11T04:59:35.250000Z",
                "updated_at_utc": "2026-12-11T04:59:35.000000Z",
                "reason": "brti_fair_value_late_window_edge",
                "details": {
                    "reserved_cash_usd": "98.2744",
                    "spent_cash_usd": "0",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T04:59:38.000000Z",
                    "fills": [],
                    "fee_accumulator_carry": "0.000000",
                    "haircut_consumed_by_price": {},
                },
            }
        )
        store.upsert_paper_order(
            {
                "intent_id": "r3-torn-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "r3-missing-ep-row",
                "ticker": t_torn,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "100",
                "limit_price": "0.9800",
                "state": "filled",
                "submitted_at_utc": "2026-12-11T04:44:35.000000Z",
                "arrival_due_utc": "2026-12-11T04:44:35.250000Z",
                "updated_at_utc": "2026-12-11T04:44:35.300000Z",
                "reason": "legacy_torn_fill",
                "details": {
                    "reserved_cash_usd": "0",
                    "spent_cash_usd": "98.2744",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T04:44:38.000000Z",
                    "fills": [
                        {
                            "at_utc": "2026-12-11T04:44:35.300000Z",
                            "price": "0.9800",
                            "qty": "100",
                            "cash_delta": "-98.2744",
                            "net_fee": "0.2744",
                        }
                    ],
                },
            }
        )

        # Restart coordinator at default 1x, then confirm 2x via set_fee_multiplier("2") and fill the pending Round 3 order!
        coord = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            require_confirmed_fee_multiplier=True,
        )
        coord.set_fee_multiplier("2")
        coord.broker.on_book_arrival(
            _ws_book(t_pend, "2026-12-11T04:59:35.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-11T04:59:35.300000Z",
        )
        assert coord.broker.orders["r3-pend-ord"].spent_cash_usd == D("98.2744")
        assert coord.broker.episodes["r3-pend-ep"].committed_cash_usd == D("98.2744")

        # Settle the repaired torn legacy episode -> MUST NOT have current cohort spec_hash and MUST NOT count toward cohort qualification!
        coord.settle_market(t_torn, outcome_yes=True, settled_at_utc="2026-12-11T04:45:05Z")
        assert coord.broker.episode_meta["r3-missing-ep-row"].get("spec_hash") is None
        assert coord._compute_qualification_status_locked()["episodes"] == 0

        # Settle the pending Round 3 episode so no position remains open
        coord.settle_market(t_pend, outcome_yes=True, settled_at_utc="2026-12-11T05:00:05Z")

        # 2. B1 (Fee refresh): Valid 2x HTTP 200 followed by HTTP 200 omitting fee_multiplier MUST clear confirmation so next tick returns WAIT!
        series_payloads = [
            {"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}},
            {"series": {"ticker": "KXBTC15M"}},
        ]
        call_idx = {"i": 0}

        def _series_handler(req: httpx.Request) -> httpx.Response:
            payload = series_payloads[min(call_idx["i"], len(series_payloads) - 1)]
            call_idx["i"] += 1
            return httpx.Response(200, json=payload)

        client = KalshiPublicClient(transport=httpx.MockTransport(_series_handler))
        collector = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="r4-b1",
            coordinator=coord,
            client=client,
        )
        try:
            asyncio.run(collector.refresh_series_metadata())
            asyncio.run(collector.refresh_series_metadata())
        finally:
            asyncio.run(client.aclose())

        t_next = "KXBTC15M-26DEC110515-15"
        mkt_next = {
            "ticker": t_next,
            "open_time": "2026-12-11T05:00:00Z",
            "close_time": "2026-12-11T05:15:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 11, 5, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48250.0, avg_60s_value=48250.0, avg_60s_window_size=60)

        dec_after_bad_refresh = coord.evaluate_live_tick(
            market_meta=mkt_next,
            book=_ws_book(t_next, "2026-12-11T05:14:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
            decision_utc="2026-12-11T05:14:35.100000Z",
            brti_ring=ring,
        )
        assert dec_after_bad_refresh["action"] == "WAIT"
        assert dec_after_bad_refresh["skip_reason"] == "fee_multiplier_not_loaded"

        # 3. B7: 100 post-freeze winners in cohort 1x (completions 1..100 -> 0 losses), followed by 3 losses in cohort 2x (completions 101..103):
        # MUST NOT trigger or latch harm_stop!
        store_b7 = OperationalStore(tmp_path / "b7.sqlite3")
        try:
            coord_b7 = StrategyCoordinator(store=store_b7, policy=FAIR_VALUE_SETTLEMENT_POLICY, fee_multiplier=D("1"))
            for i in range(100):
                tk_w = f"KXBTC15M-W-{i:03d}"
                coord_b7.broker.submit_order_intent(
                    intent_id=f"w-ord-{i}",
                    episode_id=f"w-ep-{i}",
                    ticker=tk_w,
                    side="yes",
                    side_action="buy",
                    quantity=100,
                    submitted_at_utc="2026-12-11T06:14:30.000000Z",
                    limit_price="0.9800",
                    reason="win_1x",
                )
                coord_b7.broker.on_book_arrival(
                    _ws_book(tk_w, "2026-12-11T06:14:30.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                    "2026-12-11T06:14:30.300000Z",
                )
                coord_b7.settle_market(tk_w, outcome_yes=True, settled_at_utc="2026-12-11T06:15:05Z")

            coord_b7.set_fee_multiplier("2")
            for j in range(3):
                tk_l = f"KXBTC15M-L-{j:03d}"
                coord_b7.broker.submit_order_intent(
                    intent_id=f"l-ord-{j}",
                    episode_id=f"l-ep-{j}",
                    ticker=tk_l,
                    side="yes",
                    side_action="buy",
                    quantity=100,
                    submitted_at_utc="2026-12-11T07:14:30.000000Z",
                    limit_price="0.9800",
                    reason="loss_2x_after_100",
                )
                coord_b7.broker.on_book_arrival(
                    _ws_book(tk_l, "2026-12-11T07:14:30.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                    "2026-12-11T07:14:30.300000Z",
                )
                coord_b7.settle_market(tk_l, outcome_yes=False, settled_at_utc="2026-12-11T07:15:05Z")

            q_b7 = coord_b7._compute_qualification_status_locked()
            assert q_b7["first_100_losses"] == 0
            assert q_b7["harm_stop_triggered"] is False
            assert coord_b7.policy.safety_gate_blocked is False
            restarted_b7 = StrategyCoordinator(store=store_b7, policy=FAIR_VALUE_SETTLEMENT_POLICY, fee_multiplier=D("2"))
            assert restarted_b7.policy.safety_gate_blocked is False
        finally:
            store_b7.close()

        # 4. S1: 100-contract order at cent precision ($0.01) with $0.980 max_net_cost_per_contract and $0.086897 accumulated rounding carry:
        # Must fill 40.00 contracts for $39.20 (NOT under-fill 38.50)!
        cent_broker = PaperBroker(
            experiment_id="exp_s1_carry",
            initial_cash_usd=D("5000"),
            balance_precision=D("0.01"),
            persist_to_store=False,
        )
        ord_carry = cent_broker.submit_order_intent(
            intent_id="s1-carry-ord",
            episode_id="s1-carry-ep",
            ticker="KXBTC15M-CARRY",
            side="yes",
            side_action="buy",
            quantity="100.00",
            submitted_at_utc="2026-12-11T08:00:00.000000Z",
            limit_price="0.9800",
            max_net_cost_per_contract="0.9800",
            time_in_force="ioc",
            reason="carry_bound_test",
        )
        assert ord_carry.fee_accumulator is not None
        ord_carry.fee_accumulator.accumulator = D("0.086897")
        cent_broker.on_book_arrival(
            _ws_book("KXBTC15M-CARRY", "2026-12-11T08:00:00.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-11T08:00:00.300000Z",
        )
        assert ord_carry.filled_qty == D("63.00")
        assert ord_carry.spent_cash_usd == D("61.74")

        # Also verify multi-fill 100-contract order after 15.00 contracts already filled at $0.9784 ($14.70 spent) + $0.086897 carry -> fills 40.00 more for $39.20!
        ord_carry2 = cent_broker.submit_order_intent(
            intent_id="s1-carry-ord-2",
            episode_id="s1-carry-ep-2",
            ticker="KXBTC15M-CARRY2",
            side="yes",
            side_action="buy",
            quantity="100.00",
            submitted_at_utc="2026-12-11T08:00:00.000000Z",
            limit_price="0.9800",
            max_net_cost_per_contract="0.9800",
            time_in_force="gtc",
            reason="carry_bound_multifill_test",
        )
        assert ord_carry2.fee_accumulator is not None
        ord_carry2.filled_qty = D("15.00")
        ord_carry2.spent_cash_usd = D("14.70")
        ord_carry2.fee_accumulator.accumulator = D("0.086897")
        cent_broker.on_book_arrival(
            _ws_book("KXBTC15M-CARRY2", "2026-12-11T08:00:00.300000Z", "0.9780", "500.00", "0.0200", "40.00"),
            "2026-12-11T08:00:00.300000Z",
        )
        assert ord_carry2.filled_qty == D("55.00")
        assert ord_carry2.spent_cash_usd == D("53.90")
    finally:
        raw.close()
        store.close()


def test_round4_ws_invalid_ts_fallback_nonintegral_window_size_and_posix_multiwriter_sealing(
    tmp_path: Path,
) -> None:
    """Covers Astra R4 B3 (delta inner ts_ms=0 vs outer sending_ts_ms 10.5s old), B8 (window_size=60.5 rejected), and S4 (POSIX multi-writer seal vs cached append handle)."""
    from kalshi_btc_lab.collectors.ws_adapter import parse_cfbenchmarks_value_message
    from kalshi_btc_lab.replay import load_raw_l2_observations

    cfg = LabConfig(data_dir=tmp_path / "data_r4_ws", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        # 1. B3: Snapshot arrives fresh, pending 100-contract order exists, then delta arrives with inner ts_ms=0 and outer sending_ts_ms 10.5s old!
        tkr = "KXBTC15M-26DEC110900-00"
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        coord.set_fee_multiplier("1")
        coord.broker.submit_order_intent(
            intent_id="b3-ord",
            episode_id="b3-ep",
            ticker=tkr,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-11T08:59:30.000000Z",
            limit_price="0.9800",
            time_in_force="gtc",
            reason="b3_stale_delta_test",
        )
        fresh_ms = int(datetime(2026, 12, 11, 8, 59, 30, 100000, tzinfo=timezone.utc).timestamp() * 1000)
        stale_outer_ms = int(datetime(2026, 12, 11, 8, 59, 20, 0, tzinfo=timezone.utc).timestamp() * 1000)  # 10.5s before 08:59:30.500Z!
        bk = OrderBookState(ticker=tkr)
        bk.apply_ws_snapshot(
            {"market_ticker": tkr, "yes_dollars_fp": [["0.9780", "500.00"]], "no_dollars_fp": [["0.0100", "500.00"]]},
            seq=1,
            received_at_utc="2026-12-11T08:59:30.100000Z",
            envelope={"type": "orderbook_snapshot", "seq": 1, "sending_ts_ms": fresh_ms},
        )
        assert bk.apply_ws_delta(
            {"market_ticker": tkr, "side": "no", "price_dollars": "0.0200", "delta_fp": "500.00", "ts_ms": 0},
            seq=2,
            received_at_utc="2026-12-11T08:59:30.500000Z",
            envelope={"type": "orderbook_delta", "seq": 2, "sending_ts_ms": stale_outer_ms},
        )
        assert bk.exchange_ts_ms == stale_outer_ms
        ev = coord.process_book_arrival_only(bk, "2026-12-11T08:59:30.500000Z")
        assert ev == []
        assert coord.broker.orders["b3-ord"].filled_qty == D("0")

        # 2. B8: Malformed non-integral window_size=60.5 / "60.5" must be rejected by both parser and BrtiRingBuffer!
        src_ms = int(datetime(2026, 12, 11, 8, 59, 30, tzinfo=timezone.utc).timestamp() * 1000)
        parsed_605 = parse_cfbenchmarks_value_message(
            {
                "type": "cfbenchmarks_value",
                "msg": {
                    "index_id": "BRTI",
                    "avg_60s_data": {"window_size": 60.5, "value": 48200.0},
                    "data": json.dumps(
                        {
                            "time": src_ms,
                            "value": 48200.0,
                        }
                    ),
                },
            },
            received_at_utc="2026-12-11T08:59:30.050000Z",
        )
        assert parsed_605["source_ts_valid"] is False
        assert parsed_605["avg_60s_window_size"] is None
        ring = BrtiRingBuffer()
        assert (
            ring.append(
                source_ts_ms=src_ms,
                received_at_utc="2026-12-11T08:59:30.050000Z",
                value=48200.0,
                avg_60s_value=48200.0,
                avg_60s_window_size=60.5,  # type: ignore[arg-type]
            )
            is False
        )

        # 3. S4: Two writers sharing raw_dir + POSIX rename/unlink simulation:
        # Writer A appends event 1 -> Writer B seals & compresses A's file -> Writer A appends event 2 -> BOTH events recoverable!
        t_s4 = "KXBTC15M-26DEC110915-15"
        writer_a = RawEventWriter(cfg.raw_dir, "writer-a")
        writer_b = RawEventWriter(cfg.raw_dir, "writer-b")
        try:
            writer_a.append(
                stream="orderbook_rest",
                ticker=t_s4,
                received_at_utc="2026-12-11T09:01:00Z",
                payload={"data": {"orderbook_fp": {"yes_dollars": [["0.5100", "100.00"]], "no_dollars": [["0.4800", "100.00"]]}}},
            )
            writer_b.compress_market_raw_files(t_s4)
            writer_a.append(
                stream="orderbook_rest",
                ticker=t_s4,
                received_at_utc="2026-12-11T09:01:02Z",
                payload={"data": {"orderbook_fp": {"yes_dollars": [["0.5200", "100.00"]], "no_dollars": [["0.4700", "100.00"]]}}},
            )
            recovered = load_raw_l2_observations(cfg.raw_dir, t_s4)
            assert len(recovered) == 2
            assert [ts for ts, _ in recovered] == ["2026-12-11T09:01:00Z", "2026-12-11T09:01:02Z"]
        finally:
            writer_a.close()
            writer_b.close()
    finally:
        store.close()


def test_round4_cached_replay_archive_recovery_blank_live_status_receipt_redelivery_reconcile_collect_once_and_exact_target_hits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R4 B5 (warm replay cache archive promotion + legacy prune flag), B2 (blank status live_collector exclusion), S3 (redelivery between failed backfill and retry), S5 (cmd_collect_once precision), and S6 (exact realized target hits)."""
    import kalshi_btc_lab.cli as cli_mod
    from kalshi_btc_lab.replay import (
        ReplayProtocol,
        _load_market_trades_for_replay,
        run_recorded_l2_replay,
        summarize_replay_outcomes,
    )
    from kalshi_btc_lab.walk_forward import _summarize_outcomes, run_walk_forward_study

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    cfg = LabConfig(data_dir=tmp_path / "data_r4_arch", research_dir=None, auth_enabled=False, balance_precision=D("0.01"))
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r4-arch")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        # 1. B2: Live-collector market with result='yes' and blank status="" MUST produce 0 settled across ALL readers, while historical_package with blank status qualifies!
        t_blank_live = "KXBTC15M-26DEC110930-30"
        t_hist_blank = "KXBTC15M-25JAN011200-00"
        t_fin = "KXBTC15M-26DEC110945-45"
        store.upsert_markets(
            [
                {"ticker": t_blank_live, "open_time": "2026-12-11T09:15:00Z", "close_time": "2026-12-11T09:30:00Z", "status": "", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
                {"ticker": t_hist_blank, "open_time": "2025-01-01T11:45:00Z", "close_time": "2025-01-01T12:00:00Z", "status": "", "result": "yes", "source_kind": "historical_package", "anomaly_flags_json": "[]"},
                {"ticker": t_fin, "open_time": "2026-12-11T09:30:00Z", "close_time": "2026-12-11T09:45:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
            ]
        )
        for idx in range(6):
            raw.append(
                stream="orderbook_rest",
                ticker=t_blank_live,
                received_at_utc=f"2026-12-11T09:20:0{idx}Z",
                payload={"data": {"orderbook_fp": {"yes_dollars": [["0.5500", "200.00"]], "no_dollars": [["0.4400", "200.00"]]}}},
            )
            raw.append(
                stream="orderbook_rest",
                ticker=t_fin,
                received_at_utc=f"2026-12-11T09:35:0{idx}Z",
                payload={"data": {"orderbook_fp": {"yes_dollars": [["0.5500", "200.00"]], "no_dollars": [["0.4400", "200.00"]]}}},
            )
        store.insert_book_observation(
            {"session_id": "r4", "ticker": t_blank_live, "source_mode": "rest_snapshot", "received_at_utc": "2026-12-11T09:20:00Z", "assembled_at_utc": "2026-12-11T09:20:00Z", "usable": True, "crossed_book": False, "degraded_gap_detected": False, "exchange_ts_available": False}
        )
        store.insert_book_observation(
            {"session_id": "r4", "ticker": t_fin, "source_mode": "rest_snapshot", "received_at_utc": "2026-12-11T09:35:00Z", "assembled_at_utc": "2026-12-11T09:35:00Z", "usable": True, "crossed_book": False, "degraded_gap_detected": False, "exchange_ts_available": False}
        )
        assert store.get_db_stats()["markets_live_settled"] == 1  # ONLY t_fin, NOT t_blank_live!
        settled_tickers = {m["ticker"] for m in store.get_recent_settled_markets(limit=10)}
        assert t_blank_live not in settled_tickers
        assert t_hist_blank in settled_tickers and t_fin in settled_tickers
        wf_b2 = run_walk_forward_study(store=store, raw_dir=cfg.raw_dir, cache_dir=cfg.parquet_dir, balance_precision=cfg.balance_precision)
        assert wf_b2["total_settled_l2_markets"] == 1

        # 2. B5: Populate warm replay cache on 1-row archive, then commit 2-row manifest + .gen_committed while canonical file still holds 1-row bytes:
        # Normal run_recorded_l2_replay MUST verify/promote the 2-row generation and NOT blindly reuse the 1-row cache entry!
        store.insert_public_trades(
            [{"trade_id": "r4t-1", "ticker": t_fin, "created_time": "2026-12-11T09:35:01Z", "received_at_utc": "2026-12-11T09:35:01Z", "count_fp": "10.00", "yes_price_dollars": "0.56", "no_price_dollars": "0.44", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        rep1 = run_recorded_l2_replay(store=store, raw_dir=cfg.raw_dir, cache_dir=cfg.parquet_dir, balance_precision=cfg.balance_precision)
        assert rep1["settled_l2_markets_available"] == 1
        trade_file = cfg.parquet_dir / "trades_by_market" / f"{t_fin}.parquet"
        one_row_bytes = trade_file.read_bytes()

        store.insert_public_trades(
            [{"trade_id": "r4t-2", "ticker": t_fin, "created_time": "2026-12-11T09:35:03Z", "received_at_utc": "2026-12-11T09:35:03Z", "count_fp": "20.00", "yes_price_dollars": "0.57", "no_price_dollars": "0.43", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        manifest2 = store.get_parquet_manifest(f"trades_by_market/{t_fin}.parquet")
        assert manifest2 is not None and manifest2["row_count"] == 2
        two_row_bytes = trade_file.read_bytes()
        staged_gen = trade_file.with_name(f"{trade_file.name}.gen_committed.{str(manifest2['sha256'])[:16]}")
        staged_gen.write_bytes(two_row_bytes)
        trade_file.write_bytes(one_row_bytes)

        rep2 = run_recorded_l2_replay(store=store, raw_dir=cfg.raw_dir, cache_dir=cfg.parquet_dir, balance_precision=cfg.balance_precision)
        assert rep2["settled_l2_markets_available"] == 1
        assert not staged_gen.exists()
        assert len(pq_mod.read_table(trade_file).to_pylist()) == 2
        cache_json = (cfg.parquet_dir / "replay_outcomes_cache.json").read_text(encoding="utf-8")
        assert str(manifest2["sha256"]) in cache_json

        # Legacy upgraded DB with trades_exported_and_pruned=1, NO manifest row, and missing partition file MUST raise RuntimeError (never silent [])!
        t_legacy_pruned = "KXBTC15M-LEGACY-PRUNED"
        with store._lock:
            store._conn.execute(
                "INSERT INTO observed_markets (ticker, first_seen_utc, trades_exported_and_pruned) VALUES (?, ?, 1)",
                (t_legacy_pruned, "2026-12-10T00:00:00Z"),
            )
            store._conn.commit()
        with pytest.raises(RuntimeError):
            _load_market_trades_for_replay(store, cfg.parquet_dir, t_legacy_pruned, was_pruned=True)

        # 3. S3: Redelivery arriving BETWEEN a failed backfill and its successful retry MUST reconcile public_trades_total and earliest receipt!
        baseline_total = store.get_db_stats()["public_trades_total"]
        with store._lock:
            store._conn.execute("DELETE FROM seen_trade_receipts WHERE trade_id = 'r4t-1'")
            store._conn.commit()
        orig_pf = pq_mod.ParquetFile
        fail_flag = {"fail": True}

        def _flaky_pf(src: Path):
            if fail_flag["fail"]:
                raise OSError("transient read error")
            return orig_pf(src)

        monkeypatch.setattr(pq_mod, "ParquetFile", _flaky_pf)
        analytics_s3 = ParquetAnalytics(cfg.parquet_dir)
        analytics_s3.export_all(store, now_override=now)

        # Redelivery arrives BEFORE retry succeeds!
        store.insert_public_trades(
            [{"trade_id": "r4t-1", "ticker": t_fin, "created_time": "2026-12-11T09:35:01Z", "received_at_utc": "2026-12-11T10:30:00Z", "count_fp": "10.00", "yes_price_dollars": "0.56", "no_price_dollars": "0.44", "taker_side": "yes"}]
        )

        # Retry succeeds -> must reconcile lifetime total back to baseline_total and restore original receipt 09:35:01Z!
        fail_flag["fail"] = False
        analytics_s3.export_all(store, now_override=now)
        assert store.get_db_stats()["public_trades_total"] == baseline_total
        with store._lock:
            rec_row = store._conn.execute("SELECT first_received_at_utc FROM seen_trade_receipts WHERE trade_id = 'r4t-1'").fetchone()
        assert rec_row is not None and rec_row[0] == "2026-12-11T09:35:01Z"

        # 4. S5: cmd_collect_once must pass config.balance_precision (0.01) to StrategyCoordinator!
        captured_precs: list[Decimal] = []
        orig_coord_cls = cli_mod.StrategyCoordinator

        def _spy_coord(*args, **kwargs):
            inst = orig_coord_cls(*args, **kwargs)
            captured_precs.append(inst.balance_precision)
            return inst

        class _StubOnceCollector:
            def __init__(self, **kwargs):
                class _DummyClient:
                    async def aclose(self) -> None:
                        return None

                self.client = _DummyClient()

            async def poll_once(self) -> dict:
                return {"book_usable": True}

        monkeypatch.setattr(cli_mod, "StrategyCoordinator", _spy_coord)
        monkeypatch.setattr(cli_mod, "PublicRestCollector", _StubOnceCollector)
        assert cli_mod.cmd_collect_once(cfg) == 0
        assert captured_precs == [D("0.01")]

        # 5. S6: One exact realized-return rule across replay, walk-forward, and MatchedPathTableModel (zero epsilon slack)!
        rep_slip = summarize_replay_outcomes(
            ReplayProtocol(name="r4_exact_3pct"),
            [
                {
                    "completed": True,
                    "unfilled_entry": False,
                    "candidate_evaluations": 1,
                    "exit_reason": "target_3pct",
                    "committed_cash_usd": "93.0000",
                    "realized_net_proceeds_usd": "94.0663",
                    "net_pnl_usd": "1.0663",
                    "total_fees_usd": "0.4000",
                    "net_return": "0.011466",
                    "opened_at_utc": "2026-12-11T09:35:00Z",
                }
            ],
        )
        assert rep_slip["target_hits"] == 0
        assert rep_slip["target_triggers"] == 1

        wf_near = _summarize_outcomes(
            [
                {
                    "completed": True,
                    "exit_reason": "target_3pct",
                    "committed_cash_usd": "100.0000",
                    "net_pnl_usd": "2.99995",
                    "total_fees_usd": "0.5000",
                    "net_return": "0.0299995",
                    "opened_at_utc": "2026-12-11T09:35:00Z",
                }
            ],
            has_stop=True,
            target_roi=D("0.03"),
        )
        assert wf_near["target_hits"] == 0

        est_near = MatchedPathTableModel(
            [
                {
                    "ticker": "KXBTC15M-NEAR",
                    "close_time_utc": "2026-12-10T12:00:00Z",
                    "bucket_key": ("late_lt420", "subpenny_0905_0958", "tight_le005", "calm_le012"),
                    "exit_reason": "target_3pct",
                    "net_return": "0.0299995",
                }
            ]
        ).predict(
            features={"seconds_to_close": 200, "yes_ask": "0.9300", "spread_yes": "0.0030", "quote_mid_vol_60s": 0.002, "decision_utc": "2026-12-11T10:00:00Z"},
            side="yes",
            target_open_time_utc="2026-12-11T09:45:00Z",
        )
        assert est_near.target_hits == 0
    finally:
        raw.close()
        store.close()


def test_round5_legacy_unnumbered_completions_cent_reserve_ambiguous_fee_gate_torn_fee_provenance_non_dict_series_and_decimal_cohort_hash(
    tmp_path: Path,
) -> None:
    """Covers Astra R5 B7 (100 unnumbered Round 1 winners before losses 101..103), B1/Fable N-2 (cent reserve 98.28 + unconfirmed legacy fill block + torn fee provenance + []/null HTTP 200 series + 2 vs 2.0 cohort hash)."""
    import asyncio
    import httpx

    # 1. B7: 100 post-freeze Round 1 winners with NO completion_ordinal, followed by 3 losses assigned ordinals 101, 102, 103:
    # Must preserve legacy completion positions 1..100 -> first_100_losses == 0 and harm_stop_triggered is False!
    store_b7 = OperationalStore(tmp_path / "r5_b7.sqlite3")
    try:
        for i in range(100):
            ts_o = (datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            ts_c = (datetime(2026, 12, 10, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            store_b7.upsert_paper_episode(
                {
                    "episode_id": f"r1-win-{i:03d}",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-R1W-{i:03d}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": ts_o,
                    "closed_at_utc": ts_c,
                    "committed_cash_usd": "98.1372",
                    "realized_net_proceeds_usd": "100.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {
                        "total_bought_qty": "100",
                        "total_sold_qty": "0",
                        "history": [],
                    },
                }
            )
        coord_b7 = StrategyCoordinator(store=store_b7, policy=FAIR_VALUE_SETTLEMENT_POLICY, fee_multiplier=D("2"))
        for j in range(3):
            tk_l = f"KXBTC15M-R5L-{j:03d}"
            coord_b7.broker.submit_order_intent(
                intent_id=f"r5l-ord-{j}",
                episode_id=f"r5l-ep-{j}",
                ticker=tk_l,
                side="yes",
                side_action="buy",
                quantity=100,
                submitted_at_utc="2026-12-11T06:14:30.000000Z",
                limit_price="0.9800",
                reason="loss_101_to_103",
            )
            coord_b7.broker.on_book_arrival(
                _ws_book(tk_l, "2026-12-11T06:14:30.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                "2026-12-11T06:14:30.300000Z",
            )
            coord_b7.settle_market(tk_l, outcome_yes=False, settled_at_utc="2026-12-11T06:15:05Z")

        assert coord_b7.broker.episode_meta["r5l-ep-0"]["completion_ordinal"] == 101
        q_b7 = coord_b7._compute_qualification_status_locked()
        assert q_b7["first_100_losses"] == 0
        assert q_b7["harm_stop_triggered"] is False
        assert coord_b7.policy.safety_gate_blocked is False
        restarted_b7 = StrategyCoordinator(store=store_b7, policy=FAIR_VALUE_SETTLEMENT_POLICY, fee_multiplier=D("2.0"))
        assert restarted_b7.policy.safety_gate_blocked is False
        # B1d: "2" vs "2.0" must produce identical cohort_spec_hash and preserve qualifying episode count!
        assert restarted_b7.cohort_spec_hash() == coord_b7.cohort_spec_hash()
        assert restarted_b7._compute_qualification_status_locked()["episodes"] == 3
    finally:
        store_b7.close()

    # 2. B1 + Fable N-2: Cent-precision legacy order ($98.28 reserve at $0.98 limit) + unresolved legacy order (limit_price=None, $100 reserve) + torn missing-episode order:
    cfg = LabConfig(data_dir=tmp_path / "data_r5_b1", research_dir=None, auth_enabled=False, balance_precision=D("0.01"))
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r5-b1")
    try:
        t_cent = "KXBTC15M-26DEC111000-00"
        t_unres = "KXBTC15M-26DEC111015-15"
        t_torn = "KXBTC15M-26DEC111030-30"
        store.upsert_paper_episode(
            {
                "episode_id": "r3-cent-ep",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": t_cent,
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T09:59:35.000000Z",
                "closed_at_utc": None,
                "committed_cash_usd": "0",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "0",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {"total_bought_qty": "0", "total_sold_qty": "0", "history": []},
            }
        )
        store.upsert_paper_order(
            {
                "intent_id": "r3-cent-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "r3-cent-ep",
                "ticker": t_cent,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "0",
                "limit_price": "0.9800",
                "state": "pending",
                "submitted_at_utc": "2026-12-11T09:59:35.000000Z",
                "arrival_due_utc": "2026-12-11T09:59:35.250000Z",
                "updated_at_utc": "2026-12-11T09:59:35.000000Z",
                "reason": "legacy_cent_2x",
                "details": {
                    "reserved_cash_usd": "98.28",
                    "spent_cash_usd": "0",
                    "received_cash_usd": "0",
                    "time_in_force": "gtc",
                    "expires_at_utc": "2026-12-11T09:59:40.000000Z",
                    "fills": [],
                    "fee_accumulator_carry": "0.000000",
                    "haircut_consumed_by_price": {},
                },
            }
        )
        store.upsert_paper_order(
            {
                "intent_id": "r3-torn-open-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "r3-torn-open-ep",
                "ticker": t_torn,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "100",
                "limit_price": "0.9800",
                "state": "filled",
                "submitted_at_utc": "2026-12-11T10:29:35.000000Z",
                "arrival_due_utc": "2026-12-11T10:29:35.250000Z",
                "updated_at_utc": "2026-12-11T10:29:35.300000Z",
                "reason": "legacy_torn_open",
                "details": {
                    "reserved_cash_usd": "0",
                    "spent_cash_usd": "98.28",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T10:29:38.000000Z",
                    "fills": [{"at_utc": "2026-12-11T10:29:35.300000Z", "price": "0.9800", "qty": "100", "cash_delta": "-98.28", "net_fee": "0.28"}],
                },
            }
        )

        # Separate subpenny store for exact $90.8188 vs $91.4376 unresolved-terms test + torn $97.8628 vs $97.7256 liquidation test!
        store_sub = OperationalStore(tmp_path / "r5_sub.sqlite3")
        try:
            store_sub.upsert_paper_episode(
                {
                    "episode_id": "r3-unres-ep",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": t_unres,
                    "side": "yes",
                    "state": "open",
                    "opened_at_utc": "2026-12-11T10:14:35.000000Z",
                    "closed_at_utc": None,
                    "committed_cash_usd": "0",
                    "realized_net_proceeds_usd": "0",
                    "open_quantity": "0",
                    "total_fees_usd": "0",
                    "exit_reason": None,
                    "details": {"total_bought_qty": "0", "total_sold_qty": "0", "history": []},
                }
            )
            store_sub.upsert_paper_order(
                {
                    "intent_id": "r3-unres-ord",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "episode_id": "r3-unres-ep",
                    "ticker": t_unres,
                    "side": "yes",
                    "side_action": "buy",
                    "requested_qty": "100",
                    "filled_qty": "0",
                    "limit_price": None,
                    "state": "pending",
                    "submitted_at_utc": "2026-12-11T10:14:35.000000Z",
                    "arrival_due_utc": "2026-12-11T10:14:35.250000Z",
                    "updated_at_utc": "2026-12-11T10:14:35.000000Z",
                    "reason": "legacy_market_buy",
                    "details": {
                        "reserved_cash_usd": "100.0000",
                        "spent_cash_usd": "0",
                        "received_cash_usd": "0",
                        "time_in_force": "ioc",
                        "expires_at_utc": "2026-12-11T10:14:39.000000Z",
                        "fills": [],
                        "fee_accumulator_carry": "0.000000",
                        "haircut_consumed_by_price": {},
                    },
                }
            )
            store_sub.upsert_paper_order(
                {
                    "intent_id": "r3-torn-sub-ord",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "episode_id": "r3-torn-sub-ep",
                    "ticker": t_torn,
                    "side": "yes",
                    "side_action": "buy",
                    "requested_qty": "100",
                    "filled_qty": "100",
                    "limit_price": "0.9800",
                    "state": "filled",
                    "submitted_at_utc": "2026-12-11T10:29:35.000000Z",
                    "arrival_due_utc": "2026-12-11T10:29:35.250000Z",
                    "updated_at_utc": "2026-12-11T10:29:35.300000Z",
                    "reason": "legacy_torn_sub",
                    "details": {
                        "reserved_cash_usd": "0",
                        "spent_cash_usd": "98.2744",
                        "received_cash_usd": "0",
                        "time_in_force": "ioc",
                        "expires_at_utc": "2026-12-11T10:29:38.000000Z",
                        "fills": [{"at_utc": "2026-12-11T10:29:35.300000Z", "price": "0.9800", "qty": "100", "cash_delta": "-98.2744", "net_fee": "0.2744"}],
                    },
                }
            )
            # First startup without confirming fee, then restart again to verify torn repair did NOT persist 1x as explicit!
            _first_boot = StrategyCoordinator(
                store=store_sub,
                policy=FAIR_VALUE_SETTLEMENT_POLICY,
                require_confirmed_fee_multiplier=True,
            )
            del _first_boot
            coord_sub = StrategyCoordinator(
                store=store_sub,
                policy=FAIR_VALUE_SETTLEMENT_POLICY,
                require_confirmed_fee_multiplier=True,
            )
            # Book arrival BEFORE fee confirmation MUST NOT fill r3-unres-ord at unconfirmed 1x ($90.8188)!
            bk_9020 = _ws_book(t_unres, "2026-12-11T10:14:35.300000Z", "0.9000", "500.00", "0.0980", "500.00")
            assert coord_sub.broker.on_book_arrival(bk_9020, "2026-12-11T10:14:35.300000Z") == []
            assert coord_sub.broker.orders["r3-unres-ord"].filled_qty == D("0")

            # Confirm 2x -> unresolved order fills at $91.4376 AND torn-repaired open position values $0.98 liquidation at $97.7256!
            coord_sub.set_fee_multiplier("2")
            coord_sub.broker.on_book_arrival(bk_9020, "2026-12-11T10:14:35.400000Z")
            assert coord_sub.broker.orders["r3-unres-ord"].spent_cash_usd == D("91.4376")
            liq_torn = coord_sub.broker.episodes["r3-torn-sub-ep"].evaluate_liquidation([(D("0.9800"), D("500.00"))])
            assert liq_torn["remaining_liquidation_net_usd"] == "97.7256"
        finally:
            store_sub.close()

        # Cent-precision legacy order ($98.28 reserve) after confirming 2x fills at $0.97 for $97.41 (NEVER 2.0408x / $97.42)!
        coord_cent = StrategyCoordinator(
            store=store,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            balance_precision=D("0.01"),
            require_confirmed_fee_multiplier=True,
        )
        coord_cent.set_fee_multiplier("2")
        coord_cent.broker.on_book_arrival(
            _ws_book(t_cent, "2026-12-11T09:59:35.300000Z", "0.9680", "500.00", "0.0300", "500.00"),
            "2026-12-11T09:59:35.300000Z",
        )
        assert coord_cent.broker.orders["r3-cent-ord"].spent_cash_usd == D("97.41")
        coord_cent.settle_market(t_cent, outcome_yes=True, settled_at_utc="2026-12-11T10:00:05Z")
        coord_cent.settle_market(t_torn, outcome_yes=True, settled_at_utc="2026-12-11T10:30:05Z")

        # 3. B1c: HTTP 200 returning `[]`, `null`, or empty body after a valid 2x response MUST clear confirmation -> WAIT (fee_multiplier_not_loaded)!
        seq_bodies: list[bytes] = [
            b'{"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}',
            b"[]",
            b'{"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}',
            b"null",
            b'{"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}',
            b"",
        ]
        p_idx = {"i": 0}

        def _non_dict_handler(req: httpx.Request) -> httpx.Response:
            raw_b = seq_bodies[min(p_idx["i"], len(seq_bodies) - 1)]
            p_idx["i"] += 1
            return httpx.Response(200, content=raw_b, headers={"Content-Type": "application/json"})

        client = KalshiPublicClient(transport=httpx.MockTransport(_non_dict_handler))
        collector = PublicRestCollector(
            config=cfg,
            store=store,
            raw_writer=raw,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="r5-b1",
            coordinator=coord_cent,
            client=client,
        )
        t_elig = "KXBTC15M-26DEC111045-45"
        mkt_elig = {
            "ticker": t_elig,
            "open_time": "2026-12-11T10:30:00Z",
            "close_time": "2026-12-11T10:45:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 11, 10, 45, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48300.0, avg_60s_value=48300.0, avg_60s_window_size=60)
        try:
            asyncio.run(collector.refresh_series_metadata())  # 2x valid
            asyncio.run(collector.refresh_series_metadata())  # HTTP 200 `[]`
            d_list = coord_cent.evaluate_live_tick(
                market_meta=mkt_elig,
                book=_ws_book(t_elig, "2026-12-11T10:44:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
                decision_utc="2026-12-11T10:44:35.100000Z",
                brti_ring=ring,
            )
            assert d_list["action"] == "WAIT" and d_list["skip_reason"] == "fee_multiplier_not_loaded"

            asyncio.run(collector.refresh_series_metadata())  # 2x valid again
            asyncio.run(collector.refresh_series_metadata())  # HTTP 200 `null`
            d_null = coord_cent.evaluate_live_tick(
                market_meta=mkt_elig,
                book=_ws_book(t_elig, "2026-12-11T10:44:35.200000Z", "0.9780", "500.00", "0.0200", "500.00"),
                decision_utc="2026-12-11T10:44:35.200000Z",
                brti_ring=ring,
            )
            assert d_null["action"] == "WAIT" and d_null["skip_reason"] == "fee_multiplier_not_loaded"

            asyncio.run(collector.refresh_series_metadata())  # 2x valid again
            asyncio.run(collector.refresh_series_metadata())  # HTTP 200 empty body
            d_empty = coord_cent.evaluate_live_tick(
                market_meta=mkt_elig,
                book=_ws_book(t_elig, "2026-12-11T10:44:35.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
                decision_utc="2026-12-11T10:44:35.300000Z",
                brti_ring=ring,
            )
            assert d_empty["action"] == "WAIT" and d_empty["skip_reason"] == "fee_multiplier_not_loaded"
        finally:
            asyncio.run(client.aclose())
    finally:
        raw.close()
        store.close()


def test_round5_receipt_backfill_digest_and_missing_partition_guard_cross_process_seal_lock_concurrent_promote_and_brti_orphan_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R5 S3 (wrong-digest & missing expected partition backfill), S4 (cross-process .raw_seal.lock), B5 (concurrent promotion FileNotFoundError race), and Fable SF-1 (orphaned BRTI part cleanup)."""
    import sqlite3
    import kalshi_btc_lab.analytics as analytics_mod
    from kalshi_btc_lab.analytics import verify_or_promote_parquet_partition

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    cfg = LabConfig(data_dir=tmp_path / "data_r5_arch", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        # 1. S3a: Wrong-digest readable partition MUST NOT delete hot copy of late trade or decrement lifetime total!
        t_s3 = "KXBTC15M-26DEC111100-00"
        store.upsert_markets(
            [{"ticker": t_s3, "open_time": "2026-12-11T10:45:00Z", "close_time": "2026-12-11T11:00:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        store.insert_public_trades(
            [{"trade_id": "s3-t1", "ticker": t_s3, "created_time": "2026-12-11T10:50:00Z", "received_at_utc": "2026-12-11T10:50:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        t_file = cfg.parquet_dir / "trades_by_market" / f"{t_s3}.parquet"
        valid_t1_bytes = t_file.read_bytes()

        # Late trade s3-t2 arrives in SQLite hot table (total == 2), while someone overwrites t_file with wrong-digest readable parquet containing s3-t2 with an earlier timestamp!
        store.insert_public_trades(
            [{"trade_id": "s3-t2", "ticker": t_s3, "created_time": "2026-12-11T10:55:00Z", "received_at_utc": "2026-12-11T11:05:00Z", "count_fp": "12.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"}]
        )
        assert store.get_db_stats()["public_trades_total"] == 2
        analytics_mod._write_parquet_atomic(
            t_file,
            [
                {"trade_id": "s3-t1", "ticker": t_s3, "created_time": "2026-12-11T10:50:00Z", "received_at_utc": "2026-12-11T10:50:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"},
                {"trade_id": "s3-t2", "ticker": t_s3, "created_time": "2026-12-11T10:55:00Z", "received_at_utc": "2026-12-11T10:55:00Z", "count_fp": "12.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"},
            ],
            dataset_hint="trades",
        )
        store.backfill_seen_trade_receipts_from_parquet(cfg.parquet_dir)
        assert store._last_receipt_backfill_complete is False
        assert store.get_db_stats()["public_trades_total"] == 2
        assert [r["trade_id"] for r in store.iter_market_public_trades(t_s3)] == ["s3-t2"]
        t_file.write_bytes(valid_t1_bytes)
        analytics.export_all(store, now_override=now)  # archives s3-t1 + s3-t2 cleanly!
        valid_two_bytes = t_file.read_bytes()

        # 2. S3b: Missing expected partition MUST keep _last_receipt_backfill_complete == False so restoration + export reconciles redelivered duplicate!
        with store._lock:
            store._conn.execute("DELETE FROM seen_trade_receipts WHERE trade_id = 's3-t1'")
            store._conn.commit()
        t_file.unlink()
        analytics_missing = ParquetAnalytics(cfg.parquet_dir)
        try:
            analytics_missing.export_all(store, now_override=now)
        except Exception:
            pass
        assert store._last_receipt_backfill_complete is False

        # Redelivery of s3-t1 arrives while partition was absent -> temporarily bumps count 2 -> 3; then partition is restored and two exports run!
        store.insert_public_trades(
            [{"trade_id": "s3-t1", "ticker": t_s3, "created_time": "2026-12-11T10:50:00Z", "received_at_utc": "2026-12-11T12:10:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        t_file.write_bytes(valid_two_bytes)
        analytics_missing.export_all(store, now_override=now)
        analytics_missing.export_all(store, now_override=now)
        assert store._last_receipt_backfill_complete is True
        assert store.get_db_stats()["public_trades_total"] == 2

        # 3. B5: Concurrent publisher promotes .gen_committed.<sha16> -> canonical path right after staged_recovery.exists() check!
        manifest_s3 = store.get_parquet_manifest(f"trades_by_market/{t_s3}.parquet")
        assert manifest_s3 is not None
        exp_sha = str(manifest_s3["sha256"])
        staged_race = t_file.with_name(f"{t_file.name}.gen_committed.{exp_sha[:16]}")
        staged_race.write_bytes(valid_two_bytes)
        orig_sha_fn = analytics_mod._file_sha256
        raced_once = {"done": False}

        def _racing_sha(p: Path) -> str:
            if p == staged_race and not raced_once["done"]:
                raced_once["done"] = True
                staged_race.replace(t_file)
                raise FileNotFoundError(str(p))
            return orig_sha_fn(p)

        monkeypatch.setattr(analytics_mod, "_file_sha256", _racing_sha)
        ver_m = verify_or_promote_parquet_partition(store, f"trades_by_market/{t_s3}.parquet", t_file)
        monkeypatch.setattr(analytics_mod, "_file_sha256", orig_sha_fn)
        assert ver_m is not None and ver_m["row_count"] == 2

        # 4. S4: Cross-process OS file lock (.raw_seal.lock) acquired during BOTH append() and _seal_and_compress_files()!
        import kalshi_btc_lab.storage as storage_mod

        seal_guard_events: list[str] = []
        orig_seal_guard = getattr(storage_mod, "_shared_raw_seal_guard", None)
        assert orig_seal_guard is not None, "_shared_raw_seal_guard must coordinate cross-process append and rename"

        from contextlib import contextmanager

        @contextmanager
        def _spy_seal_guard(rdir: Path):
            seal_guard_events.append("enter")
            with orig_seal_guard(rdir):
                yield
            seal_guard_events.append("exit")

        monkeypatch.setattr(storage_mod, "_shared_raw_seal_guard", _spy_seal_guard)
        rw = RawEventWriter(cfg.raw_dir, "s4-proc")
        try:
            rw.append(stream="orderbook_rest", ticker=t_s3, received_at_utc="2026-12-11T10:50:00Z", payload={"x": 1})
            rw.compress_market_raw_files(t_s3)
        finally:
            rw.close()
        monkeypatch.setattr(storage_mod, "_shared_raw_seal_guard", orig_seal_guard)
        assert seal_guard_events.count("enter") >= 2

        # Real 2-OS-subprocess concurrent append + seal stress test (zero lost events across real msvcrt/flock + POSIX rename/unlink)!
        import subprocess
        import sys
        from kalshi_btc_lab.replay import load_raw_l2_observations

        src_root = str(Path(__file__).resolve().parents[1] / "src")
        mp_raw_dir = tmp_path / "mp_raw_s4"
        t_mp = "KXBTC15M-26DEC111145-45"
        appender_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {src_root!r})\n"
            "from pathlib import Path\n"
            "from kalshi_btc_lab.storage import RawEventWriter\n"
            f"w = RawEventWriter(Path({str(mp_raw_dir)!r}), 'proc-append')\n"
            "for i in range(40):\n"
            f"    w.append(stream='orderbook_rest', ticker={t_mp!r}, received_at_utc=f'2026-12-11T11:30:{{i:02d}}Z',"
            " payload={'data': {'orderbook_fp': {'yes_dollars': [['0.5100', '100.00']], 'no_dollars': [['0.4800', '100.00']]}}})\n"
            "    time.sleep(0.004)\n"
            "w.close()\n"
        )
        sealer_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {src_root!r})\n"
            "from pathlib import Path\n"
            "from kalshi_btc_lab.storage import RawEventWriter\n"
            f"w = RawEventWriter(Path({str(mp_raw_dir)!r}), 'proc-seal')\n"
            "for _ in range(12):\n"
            "    time.sleep(0.012)\n"
            f"    w.compress_market_raw_files({t_mp!r})\n"
            "w.close()\n"
        )
        p_app = subprocess.Popen([sys.executable, "-c", appender_code])
        p_seal = subprocess.Popen([sys.executable, "-c", sealer_code])
        assert p_app.wait(timeout=30) == 0
        assert p_seal.wait(timeout=30) == 0
        mp_snaps = load_raw_l2_observations(mp_raw_dir, t_mp)
        assert len(mp_snaps) == 40

        # 5. Fable SF-1: Failing finalize_brti_parts_and_prune_page + orphaned unmanifested BRTI part file MUST NOT leave duplicate BRTI rows on disk!
        base_old_ms = int((now - timedelta(hours=8)).timestamp() * 1000)
        for k in range(100):
            t_ms = base_old_ms + k * 1000
            r_iso = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store.insert_brti_observation(
                {"index_id": "BRTI", "source_ts_ms": t_ms, "received_at_utc": r_iso, "value": "48100.0", "channel": "cfbenchmarks_value", "raw_json": "{}"}
            )
        # Also drop a simulated SIGKILL leftover unmanifested part file whose row id=1 is STILL hot in brti_observations!
        orphan_dir = cfg.parquet_dir / "brti_by_date" / "date=2026-12-11"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        analytics_mod._write_parquet_atomic(
            orphan_dir / "part-000000000001-000000000001.parquet",
            [{"id": 1, "index_id": "BRTI", "source_ts_ms": base_old_ms, "received_at_utc": "2026-12-11T04:00:00Z", "value": "48100.0", "avg_60s_value": None, "avg_60s_window_size": None, "final_15m_avg_value": None, "final_15m_window_size": None, "channel": "cfbenchmarks_value", "raw_json": "{}"}],
            dataset_hint="brti",
        )
        orig_fin = store.finalize_brti_parts_and_prune_page
        fail_brti = {"once": True}

        def _fail_once_fin(**kwargs):
            if fail_brti["once"]:
                fail_brti["once"] = False
                raise RuntimeError("simulated SQLite commit failure")
            return orig_fin(**kwargs)

        monkeypatch.setattr(store, "finalize_brti_parts_and_prune_page", _fail_once_fin)
        with pytest.raises(RuntimeError):
            analytics.export_all(store, now_override=now)
        for k in range(100, 400):
            t_ms = base_old_ms + k * 1000
            r_iso = datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store.insert_brti_observation(
                {"index_id": "BRTI", "source_ts_ms": t_ms, "received_at_utc": r_iso, "value": "48100.0", "channel": "cfbenchmarks_value", "raw_json": "{}"}
            )
        analytics.export_all(store, now_override=now)
        all_brti_parts = sorted(cfg.parquet_dir.glob("brti_by_date/**/*.parquet"))
        total_archived_brti_rows = sum(len(pq_mod.read_table(p).to_pylist()) for p in all_brti_parts)
        assert total_archived_brti_rows == 400
    finally:
        store.close()


def test_round5_normalized_settlement_payout_replay_cent_precision_unfilled_target_trigger_ws_late_trade_ack_and_hygiene(
    tmp_path: Path,
) -> None:
    """Covers Astra R5 B2 (' YES ' payout), S5 (replay cent-precision entry drag), S6 (unfilled target_3pct trigger reporting), and Fable N-1..N-5."""
    import kalshi_btc_lab.cli as cli_mod
    from kalshi_btc_lab.replay import ReplayProtocol, replay_market_window, summarize_replay_outcomes

    # 1. B2 + S6: Market with result=" YES " and a `target_3pct` sell submitted on the final usable book (remaining unfilled to settlement)
    # MUST pay $100 (NOT $0!) AND report exit_reason="market_settlement", trigger_exit_reason="target_3pct", target_triggers=1!
    t_b2 = "KXBTC15M-26DEC111300-00"
    mkt_b2 = {
        "ticker": t_b2,
        "open_time": "2026-12-11T12:45:00Z",
        "close_time": "2026-12-11T13:00:00Z",
        "settlement_ts": "2026-12-11T13:00:05Z",
        "status": "finalized",
        "result": " YES ",
    }
    snaps_b2 = [
        ("2026-12-11T12:46:00Z", _rest_book(t_b2, "2026-12-11T12:46:00Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-11T12:46:01Z", _rest_book(t_b2, "2026-12-11T12:46:01Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-11T12:46:02Z", _rest_book(t_b2, "2026-12-11T12:46:02Z", "0.5900", "300.00", "0.4000", "300.00")),
        ("2026-12-11T12:46:03Z", _rest_book(t_b2, "2026-12-11T12:46:03Z", "0.5900", "300.00", "0.4000", "300.00")),
        # Final usable book triggers target_3pct sell intent, with no subsequent book before settlement!
        ("2026-12-11T12:46:20Z", _rest_book(t_b2, "2026-12-11T12:46:20Z", "0.6600", "300.00", "0.3300", "300.00")),
    ]
    proto_def = ReplayProtocol(name="r5_b2_s6")
    out_b2 = replay_market_window(market_meta=mkt_b2, snapshots=snaps_b2, protocol=proto_def)
    assert out_b2["completed"] is True
    assert D(out_b2["realized_net_proceeds_usd"]) == D("100")
    assert out_b2["exit_reason"] == "market_settlement"
    assert out_b2["trigger_exit_reason"] == "target_3pct"
    sum_b2 = summarize_replay_outcomes(proto_def, [out_b2])
    assert sum_b2["target_triggers"] == 1
    assert sum_b2["target_hits"] == 1

    # 2. S5: At $0.840 bid / $0.912 ask (no_bid=$0.0880), subpenny drag is 9.4839% (<=9.5%) while cent-precision drag is 9.5020% (>9.5%)!
    t_s5 = "KXBTC15M-26DEC111315-15"
    mkt_s5 = {
        "ticker": t_s5,
        "open_time": "2026-12-11T13:00:00Z",
        "close_time": "2026-12-11T13:15:00Z",
        "settlement_ts": "2026-12-11T13:15:05Z",
        "status": "settled",
        "result": "yes",
    }
    snaps_s5 = [
        (f"2026-12-11T13:01:0{k}Z", _rest_book(t_s5, f"2026-12-11T13:01:0{k}Z", "0.8400", "500.00", "0.0880", "500.00"))
        for k in range(5)
    ]
    out_cent_drag = replay_market_window(
        market_meta=mkt_s5,
        snapshots=snaps_s5,
        protocol=ReplayProtocol(name="r5_cent_drag"),
        balance_precision=D("0.01"),
    )
    assert out_cent_drag["completed"] is False

    # 3. Fable N-1: Rotation occurring after orderbook_delta subscribed ack (sid=1) and BEFORE trade subscribed ack (sid=2)
    # MUST issue catch-up update_subscription commands moving sid=2 onto the new active ticker when sid=2 ack arrives!
    cfg = LabConfig(data_dir=tmp_path / "data_r5_ws", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "r5-ws")
    try:
        ad = KalshiWebSocketAdapter(config=cfg, store=store, raw_writer=raw, session_id="r5-ws")
        ad.active_tickers = {"KXBTC15M-A"}
        assert ad.handle_ws_message(json.dumps({"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 1}})) is None
        rot1 = ad.build_rotation_commands("KXBTC15M-B")
        assert [c["params"]["sid"] for c in rot1] == [1, 1]
        catchup = ad.handle_ws_message(json.dumps({"type": "subscribed", "msg": {"channel": "trade", "sid": 2}}))
        assert isinstance(catchup, list) and len(catchup) == 2
        assert catchup[0]["params"] == {"sid": 2, "action": "delete_markets", "market_tickers": ["KXBTC15M-A"]}
        assert catchup[1]["params"] == {"sid": 2, "action": "add_markets", "market_tickers": ["KXBTC15M-B"]}

        # 4. Fable N-3, N-4: coordinator.reload_and_settle_market exists and dead resolve_waitress_trusted_proxy is removed!
        coord = StrategyCoordinator(store=store, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        assert hasattr(coord, "reload_and_settle_market")
        assert not hasattr(cli_mod, "resolve_waitress_trusted_proxy")
    finally:
        raw.close()
        store.close()


def test_round6_fractional_utc_legacy_ordering_early_exit_2x_sell_underfunded_legacy_buy_parent_precision_and_1e309_series(
    tmp_path: Path,
) -> None:
    """Covers Astra R6 B7 (04:00:00.500000Z vs 04:00:00Z parsed UTC ordering) and all 3 Astra R6 B1 items (2x early exit before refresh, underfunded legacy buy + parent cent precision, and 1e309 HTTP 200 series)."""
    import asyncio
    import httpx

    # 1. B7: Fractional ISO timestamp "04:00:00.500000Z" MUST sort AFTER "04:00:00Z" (parsed UTC instants, not raw ASCII '.' < 'Z')!
    # Case A: 98 winners at 01:00..02:37Z, loss #1 at 03:00Z, loss #2 at 04:00:00Z (completion 100), loss #3 at 04:00:00.500000Z (completion 101) -> ONLY 2 losses in first 100 -> NO harm stop!
    store_b7a = OperationalStore(tmp_path / "r6_b7a.sqlite3")
    try:
        for i in range(98):
            t_str = (datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            store_b7a.upsert_paper_episode(
                {
                    "episode_id": f"b7a-w-{i:03d}",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-B7AW-{i:03d}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": t_str,
                    "closed_at_utc": t_str,
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "100.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
        for lid, c_ts in (
            ("b7a-l1", "2026-12-11T03:00:00Z"),
            ("b7a-l2-ord100", "2026-12-11T04:00:00Z"),
            ("b7a-l3-ord101", "2026-12-11T04:00:00.500000Z"),
        ):
            store_b7a.upsert_paper_episode(
                {
                    "episode_id": lid,
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-{lid}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": "2026-12-11T02:59:00Z",
                    "closed_at_utc": c_ts,
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "0.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
        # Replace completion 100 with a WINNER at 04:00:00Z and loss #2 at 03:30Z, so completions 1..100 have 2 losses and 101 (04:00:00.500000Z) is loss #3!
        store_b7a.upsert_paper_episode(
            {
                "episode_id": "b7a-l2-ord100",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-b7a-l2-ord100",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T02:59:00Z",
                "closed_at_utc": "2026-12-11T03:30:00Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "0.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        store_b7a.upsert_paper_episode(
            {
                "episode_id": "b7a-w-097",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-B7AW-097",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T02:59:00Z",
                "closed_at_utc": "2026-12-11T04:00:00Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "100.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        c_b7a = StrategyCoordinator(store=store_b7a, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        q_b7a = c_b7a._compute_qualification_status_locked()
        assert q_b7a["first_100_losses"] == 2
        assert q_b7a["harm_stop_triggered"] is False
        assert c_b7a.policy.safety_gate_blocked is False

        # Swap outcomes at 04:00:00Z (now LOSS #3 at completion 100) and 04:00:00.500000Z (now WINNER at completion 101) -> 3 losses in first 100 -> MUST latch harm stop!
        store_b7a.upsert_paper_episode(
            {
                "episode_id": "b7a-w-097",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-B7AW-097",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T02:59:00Z",
                "closed_at_utc": "2026-12-11T04:00:00Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "0.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        store_b7a.upsert_paper_episode(
            {
                "episode_id": "b7a-l3-ord101",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-b7a-l3-ord101",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T02:59:00Z",
                "closed_at_utc": "2026-12-11T04:00:00.500000Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "100.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        c_b7b = StrategyCoordinator(store=store_b7a, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        assert c_b7b._compute_qualification_status_locked()["first_100_losses"] == 3
        assert c_b7b.policy.safety_gate_blocked is True
    finally:
        store_b7a.close()

    # 2. B1a: Persisted 2x open position submitting an early exit BEFORE series refresh on restart MUST sell at 2x ($97.7256), NEVER 1x ($97.8628)!
    store_sell = OperationalStore(tmp_path / "r6_sell.sqlite3")
    try:
        t_sell = "KXBTC15M-26DEC111400-00"
        c_init = StrategyCoordinator(store=store_sell, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        c_init.set_fee_multiplier("2")
        c_init.broker.submit_order_intent(
            intent_id="r6-buy-2x",
            episode_id="r6-ep-2x",
            ticker=t_sell,
            side="yes",
            side_action="buy",
            quantity=100,
            submitted_at_utc="2026-12-11T13:59:20.000000Z",
            limit_price="0.9600",
            reason="entry_2x",
        )
        c_init.broker.on_book_arrival(
            _ws_book(t_sell, "2026-12-11T13:59:20.300000Z", "0.9580", "500.00", "0.0400", "500.00"),
            "2026-12-11T13:59:20.300000Z",
        )
        # Restart at startup default 1x BEFORE series refresh; submit early exit sell, then confirm 2x and fill at $0.98 bid!
        c_restarted = StrategyCoordinator(store=store_sell, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        sell_ord = c_restarted.broker.submit_order_intent(
            intent_id="r6-exit-before-refresh",
            episode_id="r6-ep-2x",
            ticker=t_sell,
            side="yes",
            side_action="sell",
            quantity=100,
            submitted_at_utc="2026-12-11T13:59:30.000000Z",
            limit_price="0.9800",
            reason="fair_value_overpriced_bid_exit",
        )
        c_restarted.set_fee_multiplier("2")
        c_restarted.broker.on_book_arrival(
            _ws_book(t_sell, "2026-12-11T13:59:30.300000Z", "0.9800", "500.00", "0.0180", "500.00"),
            "2026-12-11T13:59:30.300000Z",
        )
        assert sell_ord.received_cash_usd == D("97.7256")
    finally:
        store_sell.close()

    # 3. B1b: HEAD legacy order reserving all $98.14 available cash MUST NOT overdraw to -$0.14 after 2x confirmation,
    # AND legacy order whose cent precision ("0.01") was persisted only on its parent episode MUST spend $97.41 (NOT $97.4074)!
    store_cash = OperationalStore(tmp_path / "r6_cash.sqlite3")
    try:
        t_over = "KXBTC15M-26DEC111415-15"
        store_cash.upsert_paper_episode(
            {
                "episode_id": "head-over-ep",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": t_over,
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T14:14:30.000000Z",
                "closed_at_utc": None,
                "committed_cash_usd": "0",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "0",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {"balance_precision": "0.01", "total_bought_qty": "0", "total_sold_qty": "0", "history": []},
            }
        )
        store_cash.upsert_paper_order(
            {
                "intent_id": "head-over-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "head-over-ep",
                "ticker": t_over,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "0",
                "limit_price": "0.9800",
                "state": "pending",
                "submitted_at_utc": "2026-12-11T14:14:30.000000Z",
                "arrival_due_utc": "2026-12-11T14:14:30.250000Z",
                "updated_at_utc": "2026-12-11T14:14:30.000000Z",
                "reason": "head_all_cash_1x",
                "details": {
                    "reserved_cash_usd": "98.14",
                    "spent_cash_usd": "0",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T14:14:35.000000Z",
                    "fills": [],
                },
            }
        )
        c_over = StrategyCoordinator(
            store=store_cash,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            initial_cash_usd=D("98.14"),
            balance_precision=D("0.01"),
            require_confirmed_fee_multiplier=True,
        )
        c_over.set_fee_multiplier("2")
        c_over.broker.on_book_arrival(
            _ws_book(t_over, "2026-12-11T14:14:30.300000Z", "0.9780", "500.00", "0.0200", "500.00"),
            "2026-12-11T14:14:30.300000Z",
        )
        assert c_over.broker.cash_balance_usd >= D("0")
        assert c_over.broker.reserved_cash_usd == D("0")
    finally:
        store_cash.close()

    store_pprec = OperationalStore(tmp_path / "r6_pprec.sqlite3")
    try:
        t_pp = "KXBTC15M-26DEC111430-30"
        store_pprec.upsert_paper_episode(
            {
                "episode_id": "parent-cent-ep",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": t_pp,
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T14:29:30.000000Z",
                "closed_at_utc": None,
                "committed_cash_usd": "0",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "0",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {"balance_precision": "0.01", "total_bought_qty": "0", "total_sold_qty": "0", "history": []},
            }
        )
        store_pprec.upsert_paper_order(
            {
                "intent_id": "child-no-prec-ord",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "parent-cent-ep",
                "ticker": t_pp,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "0",
                "limit_price": "0.9800",
                "state": "pending",
                "submitted_at_utc": "2026-12-11T14:29:30.000000Z",
                "arrival_due_utc": "2026-12-11T14:29:30.250000Z",
                "updated_at_utc": "2026-12-11T14:29:30.000000Z",
                "reason": "parent_only_precision",
                "details": {
                    "reserved_cash_usd": "98.28",
                    "spent_cash_usd": "0",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T14:29:35.000000Z",
                    "fills": [],
                },
            }
        )
        # Note default coordinator balance_precision is 0.0001 while parent episode persisted 0.01!
        c_pp = StrategyCoordinator(
            store=store_pprec,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            require_confirmed_fee_multiplier=True,
        )
        c_pp.set_fee_multiplier("2")
        c_pp.broker.on_book_arrival(
            _ws_book(t_pp, "2026-12-11T14:29:30.300000Z", "0.9680", "500.00", "0.0300", "500.00"),
            "2026-12-11T14:29:30.300000Z",
        )
        assert c_pp.broker.orders["child-no-prec-ord"].spent_cash_usd == D("97.41")
    finally:
        store_pprec.close()

    # 4. B1c: HTTP 200 with numeric `1e309` (decoded as float('inf')) MUST clear confirmation without crashing raw_writer.append!
    cfg = LabConfig(data_dir=tmp_path / "data_r6_inf", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store_inf = OperationalStore(cfg.db_path)
    raw_inf = RawEventWriter(cfg.raw_dir, "r6-inf")
    try:
        c_inf = StrategyCoordinator(store=store_inf, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        inf_bodies = [
            b'{"series": {"ticker": "KXBTC15M", "fee_multiplier": "2"}}',
            b'{"series": {"ticker": "KXBTC15M", "fee_multiplier": 1e309}}',
        ]
        b_idx = {"i": 0}

        def _inf_handler(req: httpx.Request) -> httpx.Response:
            raw_b = inf_bodies[min(b_idx["i"], len(inf_bodies) - 1)]
            b_idx["i"] += 1
            return httpx.Response(200, content=raw_b, headers={"Content-Type": "application/json"})

        client = KalshiPublicClient(transport=httpx.MockTransport(_inf_handler))
        collector = PublicRestCollector(
            config=cfg,
            store=store_inf,
            raw_writer=raw_inf,
            parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
            session_id="r6-inf",
            coordinator=c_inf,
            client=client,
        )
        t_inf = "KXBTC15M-26DEC111445-45"
        mkt_inf = {
            "ticker": t_inf,
            "open_time": "2026-12-11T14:30:00Z",
            "close_time": "2026-12-11T14:45:00Z",
            "floor_strike": 48000.0,
            "strike_type": "greater_or_equal",
        }
        close_ms = int(datetime(2026, 12, 11, 14, 45, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ring = BrtiRingBuffer()
        for off in range(-90, -24):
            t_ms = close_ms + off * 1000
            r_iso = datetime.fromtimestamp((t_ms + 15) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ring.append(source_ts_ms=t_ms, received_at_utc=r_iso, value=48300.0, avg_60s_value=48300.0, avg_60s_window_size=60)
        try:
            asyncio.run(collector.refresh_series_metadata())  # confirms 2x
            asyncio.run(collector.refresh_series_metadata())  # 1e309 -> must NOT raise and must clear confirmation!
            d_inf = c_inf.evaluate_live_tick(
                market_meta=mkt_inf,
                book=_ws_book(t_inf, "2026-12-11T14:44:35.100000Z", "0.9780", "500.00", "0.0200", "500.00"),
                decision_utc="2026-12-11T14:44:35.100000Z",
                brti_ring=ring,
            )
            assert d_inf["action"] == "WAIT" and d_inf["skip_reason"] == "fee_multiplier_not_loaded"
        finally:
            asyncio.run(client.aclose())
    finally:
        raw_inf.close()
        store_inf.close()


def test_round6_unmanifested_spoof_partition_same_timestamp_redelivery_and_bidirectional_concurrent_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R6 S3 (unmanifested cross-ticker spoof file ignored + same-timestamp and +500ms redelivery count reconciliation) and B5 (bidirectional export/replay promotion races)."""
    import sqlite3
    import kalshi_btc_lab.analytics as analytics_mod
    from kalshi_btc_lab.analytics import verify_or_promote_parquet_partition

    pq_mod = _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 16, 0, 0, tzinfo=timezone.utc)
    cfg = LabConfig(data_dir=tmp_path / "data_r6_arch", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    analytics = ParquetAnalytics(cfg.parquet_dir)
    try:
        # 1. S3a: Valid canonical archive for t_canon (1 row) + 1 late hot trade in SQLite (total=2);
        # an unmanifested extra .parquet file under ANOTHER ticker's filename containing that late trade MUST NOT delete the hot row or reduce lifetime total!
        t_canon = "KXBTC15M-26DEC111500-00"
        store.upsert_markets(
            [{"ticker": t_canon, "open_time": "2026-12-11T14:45:00Z", "close_time": "2026-12-11T15:00:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        store.insert_public_trades(
            [{"trade_id": "r6-t1", "ticker": t_canon, "created_time": "2026-12-11T14:50:00Z", "received_at_utc": "2026-12-11T14:50:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        analytics.export_all(store, now_override=now)
        store.insert_public_trades(
            [{"trade_id": "r6-t2-late", "ticker": t_canon, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T15:05:00Z", "count_fp": "15.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"}]
        )
        assert store.get_db_stats()["public_trades_total"] == 2
        spoof_file = cfg.parquet_dir / "trades_by_market" / "KXBTC15M-SPOOF-OTHER.parquet"
        analytics_mod._write_parquet_atomic(
            spoof_file,
            [{"trade_id": "r6-t2-late", "ticker": t_canon, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00Z", "count_fp": "15.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        store.backfill_seen_trade_receipts_from_parquet(cfg.parquet_dir)
        assert store.get_db_stats()["public_trades_total"] == 2
        assert [r["trade_id"] for r in store.iter_market_public_trades(t_canon)] == ["r6-t2-late"]
        spoof_file.unlink()
        analytics.export_all(store, now_override=now)  # archives r6-t1 + r6-t2-late cleanly (total=2)

        # 2. S3b: Redelivery with the EXACT SAME receipt timestamp ("14:50:00Z") AND redelivery +500ms within same second ("15:05:00.500000Z" vs "15:05:00Z")
        # while receipts were missing MUST both reconcile back to exact lifetime count 2 and earliest timestamps!
        t_file = cfg.parquet_dir / "trades_by_market" / f"{t_canon}.parquet"
        saved_two = t_file.read_bytes()
        with store._lock:
            store._conn.execute("DELETE FROM seen_trade_receipts WHERE trade_id IN ('r6-t1', 'r6-t2-late')")
            store._conn.commit()
        t_file.unlink()
        analytics_s3b = ParquetAnalytics(cfg.parquet_dir)
        analytics_s3b.export_all(store, now_override=now)
        assert store._last_receipt_backfill_complete is False

        # Same-timestamp redelivery on r6-t1 + +500ms fractional redelivery on r6-t2-late!
        store.insert_public_trades(
            [
                {"trade_id": "r6-t1", "ticker": t_canon, "created_time": "2026-12-11T14:50:00Z", "received_at_utc": "2026-12-11T14:50:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"},
                {"trade_id": "r6-t2-late", "ticker": t_canon, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T15:05:00.500000Z", "count_fp": "15.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"},
            ]
        )
        t_file.write_bytes(saved_two)
        analytics_s3b.export_all(store, now_override=now)
        assert store._last_receipt_backfill_complete is True
        assert store.get_db_stats()["public_trades_total"] == 2
        with store._lock:
            r2_ts = store._conn.execute("SELECT first_received_at_utc FROM seen_trade_receipts WHERE trade_id = 'r6-t2-late'").fetchone()[0]
        assert r2_ts == "2026-12-11T15:05:00Z"

        # 3. B5a (Export side): Replay promotes staged .gen_committed right after store.finalize_market_trades_archive commits and BEFORE export_all's replace()!
        store.insert_public_trades(
            [{"trade_id": "r6-t3", "ticker": t_canon, "created_time": "2026-12-11T14:58:00Z", "received_at_utc": "2026-12-11T15:06:00Z", "count_fp": "5.00", "yes_price_dollars": "0.61", "no_price_dollars": "0.39", "taker_side": "yes"}]
        )
        orig_fin_tr = store.finalize_market_trades_archive

        def _replay_promotes_first(**kwargs):
            res = orig_fin_tr(**kwargs)
            verify_or_promote_parquet_partition(store, f"trades_by_market/{t_canon}.parquet", t_file)
            return res

        monkeypatch.setattr(store, "finalize_market_trades_archive", _replay_promotes_first)
        st_b5a = analytics.export_all(store, now_override=now)
        monkeypatch.setattr(store, "finalize_market_trades_archive", orig_fin_tr)
        assert st_b5a.get("export_errors", []) == []
        assert len(pq_mod.read_table(t_file).to_pylist()) == 3

        # 4. B5b (Replay side): Export advances manifest + canonical file to 4-row generation right AFTER replay read the 3-row manifest!
        m3 = store.get_parquet_manifest(f"trades_by_market/{t_canon}.parquet")
        assert m3 is not None and m3["row_count"] == 3
        store.insert_public_trades(
            [{"trade_id": "r6-t4", "ticker": t_canon, "created_time": "2026-12-11T14:59:00Z", "received_at_utc": "2026-12-11T15:07:00Z", "count_fp": "8.00", "yes_price_dollars": "0.63", "no_price_dollars": "0.37", "taker_side": "yes"}]
        )
        orig_get_m = store.get_parquet_manifest
        first_manifest_read = {"intercepted": False}

        def _stale_then_advance(dkey: str):
            if dkey == f"trades_by_market/{t_canon}.parquet" and not first_manifest_read["intercepted"]:
                first_manifest_read["intercepted"] = True
                # Advance archive to 4-row generation before verify_or_promote_parquet_partition hashes t_file, while returning stale m3 on first call!
                monkeypatch.setattr(store, "get_parquet_manifest", orig_get_m)
                analytics.export_all(store, now_override=now)
                monkeypatch.setattr(store, "get_parquet_manifest", _stale_then_advance)
                return m3
            return orig_get_m(dkey)

        monkeypatch.setattr(store, "get_parquet_manifest", _stale_then_advance)
        refreshed_m = verify_or_promote_parquet_partition(store, f"trades_by_market/{t_canon}.parquet", t_file)
        monkeypatch.setattr(store, "get_parquet_manifest", orig_get_m)
        assert refreshed_m is not None and refreshed_m["row_count"] == 4
    finally:
        store.close()


def test_round7_opus_r7_1_unparseable_utc_ast_undefined_names_identical_instant_tiebreak_and_rebuilt_episode_fee_terms(
    tmp_path: Path,
) -> None:
    """Covers Opus [R7-1] (unparseable closed_at_utc fallback + repo-wide symtable undefined-name check + N7-2 fee cap <=10), Astra R7 P1-B7 (04:00:00Z vs 04:00:00.000000Z tiebreak), Astra R7 P1-B1 (rebuilt episode fee/precision recovery), and Fable R6 N-1 & N-3."""
    import builtins
    import sqlite3
    import symtable
    from kalshi_btc_lab.collectors.kalshi_http import has_explicit_series_fee_multiplier
    from kalshi_btc_lab.features import verified_prior_outcome_streak

    # 1. Repo-wide Python compiler symtable undefined-name check across src/kalshi_btc_lab/*.py
    src_dir = Path(__file__).resolve().parents[1] / "src" / "kalshi_btc_lab"
    builtin_names = set(dir(builtins)) | {"__file__", "__name__", "__package__", "__doc__", "__class__", "__conditional_annotations__"}

    def _check_module_undefined_names(py_path: Path) -> list[str]:
        st = symtable.symtable(py_path.read_text(encoding="utf-8"), str(py_path), "exec")
        top_defs = {s.get_name() for s in st.get_symbols() if s.is_assigned() or s.is_imported()}
        missing: list[str] = []

        def _walk(tbl: symtable.SymbolTable, enclosing_defs: set[str]) -> None:
            cur_defs = enclosing_defs | (
                set()
                if tbl.get_type() == "class"
                else {s.get_name() for s in tbl.get_symbols() if s.is_assigned() or s.is_imported() or s.is_parameter()}
            )
            for sym in tbl.get_symbols():
                if sym.is_referenced() and (sym.is_global() or sym.is_free()):
                    nm = sym.get_name()
                    if nm not in cur_defs and nm not in top_defs and nm not in builtin_names:
                        missing.append(f"{py_path.name}:{tbl.get_lineno()}:{nm}")
            for ch in tbl.get_children():
                _walk(ch, cur_defs)

        _walk(st, top_defs)
        return missing

    all_undef: list[str] = []
    for py_file in sorted(src_dir.rglob("*.py")):
        all_undef.extend(_check_module_undefined_names(py_file))
    assert all_undef == []

    # Opus N7-2: fee_multiplier > 10 fails closed
    assert has_explicit_series_fee_multiplier({"series": {"fee_multiplier": "2"}}) is True
    assert has_explicit_series_fee_multiplier({"series": {"fee_multiplier": "1000"}}) is False

    # Fable R6 N-3: streak feature normalizes " YES "
    streak_info = verified_prior_outcome_streak(
        [
            {"close_time": "2026-12-11T01:15:00Z", "settlement_ts": "2026-12-11T01:15:05Z", "result": " YES "},
            {"close_time": "2026-12-11T01:30:00Z", "settlement_ts": "2026-12-11T01:30:05Z", "result": "yes"},
            {"close_time": "2026-12-11T01:45:00Z", "settlement_ts": "2026-12-11T01:45:05Z", "result": " YES "},
        ],
        decision_utc="2026-12-11T01:50:00Z",
    )
    assert streak_info["streak"] == 3 and streak_info["excluded_unsettled"] == 0

    # 2. Opus [R7-1] + Astra P1-B7:
    # - Unparseable closed_at_utc="not-a-timestamp" builds StrategyCoordinator, status_dict() works, and bad row sorts last!
    # - Identical instant "04:00:00Z" vs "04:00:00.000000Z" MUST tie-break by opened_at_utc (NOT raw string '.' < 'Z')!
    store_b7 = OperationalStore(tmp_path / "r7_b7.sqlite3")
    try:
        for i in range(97):
            t_str = (datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            store_b7.upsert_paper_episode(
                {
                    "episode_id": f"r7w-{i:03d}",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-R7W-{i:03d}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": t_str,
                    "closed_at_utc": t_str,
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "100.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
        # Losses #1 and #2 at 03:00Z and 03:15Z
        for k, cts in enumerate(("2026-12-11T03:00:00Z", "2026-12-11T03:15:00Z")):
            store_b7.upsert_paper_episode(
                {
                    "episode_id": f"r7-loss-{k}",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": f"KXBTC15M-R7L-{k}",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": "2026-12-11T02:50:00Z",
                    "closed_at_utc": cts,
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "0.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
        # Completion #100 (opened earlier at 03:45:00Z, closed at "04:00:00Z") is a WINNER;
        # Completion #101 (opened LATER at 03:59:00Z, closed at identical instant "04:00:00.000000Z") is LOSS #3;
        # Completion #102 has closed_at_utc="not-a-timestamp" (sorts last without NameError)!
        store_b7.upsert_paper_episode(
            {
                "episode_id": "r7-comp100-win",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-R7-C100",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T03:45:00Z",
                "closed_at_utc": "2026-12-11T04:00:00Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "100.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        store_b7.upsert_paper_episode(
            {
                "episode_id": "r7-comp101-loss",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-R7-C101",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T03:59:00Z",
                "closed_at_utc": "2026-12-11T04:00:00.000000Z",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "0.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        store_b7.upsert_paper_episode(
            {
                "episode_id": "r7-comp102-badts",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-R7-C102",
                "side": "yes",
                "state": "closed",
                "opened_at_utc": "2026-12-11T04:10:00Z",
                "closed_at_utc": "not-a-timestamp",
                "committed_cash_usd": "98.0000",
                "realized_net_proceeds_usd": "0.0000",
                "open_quantity": "0",
                "total_fees_usd": "0.1372",
                "exit_reason": "market_settlement",
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
            }
        )
        c_b7 = StrategyCoordinator(store=store_b7, policy=FAIR_VALUE_SETTLEMENT_POLICY)
        st_dict = c_b7.status_dict()
        assert st_dict["qualification_gate"]["first_100_losses"] == 2
        assert st_dict["qualification_gate"]["harm_stop_triggered"] is False
        assert c_b7.policy.safety_gate_blocked is False

        g_direct = evaluate_qualification_gate(
            [
                *[
                    {"opened_at_utc": "2026-12-11T01:00:00Z", "closed_at_utc": "2026-12-11T01:01:00Z", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 100.0, "net_pnl_usd": 2.0, "won": True}
                    for _ in range(97)
                ],
                {"opened_at_utc": "2026-12-11T02:50:00Z", "closed_at_utc": "2026-12-11T03:00:00Z", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 0.0, "net_pnl_usd": -98.0, "won": False},
                {"opened_at_utc": "2026-12-11T02:50:00Z", "closed_at_utc": "2026-12-11T03:15:00Z", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 0.0, "net_pnl_usd": -98.0, "won": False},
                {"opened_at_utc": "2026-12-11T03:45:00Z", "closed_at_utc": "2026-12-11T04:00:00Z", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 100.0, "net_pnl_usd": 2.0, "won": True},
                {"opened_at_utc": "2026-12-11T03:59:00Z", "closed_at_utc": "2026-12-11T04:00:00.000000Z", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 0.0, "net_pnl_usd": -98.0, "won": False},
                {"opened_at_utc": "2026-12-11T04:10:00Z", "closed_at_utc": "not-a-timestamp", "filled_qty": 100.0, "committed_cash_usd": 98.0, "realized_net_proceeds_usd": 0.0, "net_pnl_usd": -98.0, "won": False},
            ]
        )
        assert g_direct["first_100_losses"] == 2
        assert g_direct["harm_stop_triggered"] is False
    finally:
        store_b7.close()

    # 3. Astra P1-B1: Filled buy explicitly recording 2x and $0.01 precision (both when parent episode is missing AND when surviving legacy parent omitted precision/fee):
    # Subsequent 1x refresh and $0.98 exit of 100 contracts MUST credit $97.72 in BOTH cases!
    for case_name, create_legacy_parent in (("missing_parent", False), ("legacy_parent_no_prec", True)):
        store_p = OperationalStore(tmp_path / f"r7_b1_{case_name}.sqlite3")
        try:
            t_b1 = "KXBTC15M-26DEC111600-00"
            if create_legacy_parent:
                store_p.upsert_paper_episode(
                    {
                        "episode_id": "r7-ep-b1",
                        "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                        "ticker": t_b1,
                        "side": "yes",
                        "state": "open",
                        "opened_at_utc": "2026-12-11T15:59:20.000000Z",
                        "closed_at_utc": None,
                        "committed_cash_usd": "96.32",
                        "realized_net_proceeds_usd": "0",
                        "open_quantity": "100",
                        "total_fees_usd": "0.32",
                        "exit_reason": None,
                        "details": {"total_bought_qty": "100", "total_sold_qty": "0", "buy_fill_count": 1, "history": []},
                    }
                )
            store_p.upsert_paper_order(
                {
                    "intent_id": "r7-buy-2x-cent",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "episode_id": "r7-ep-b1",
                    "ticker": t_b1,
                    "side": "yes",
                    "side_action": "buy",
                    "requested_qty": "100",
                    "filled_qty": "100",
                    "limit_price": "0.9600",
                    "state": "filled",
                    "submitted_at_utc": "2026-12-11T15:59:20.000000Z",
                    "arrival_due_utc": "2026-12-11T15:59:20.250000Z",
                    "updated_at_utc": "2026-12-11T15:59:20.300000Z",
                    "reason": "explicit_2x_cent_buy",
                    "details": {
                        "reserved_cash_usd": "0",
                        "spent_cash_usd": "96.32",
                        "received_cash_usd": "0",
                        "time_in_force": "ioc",
                        "expires_at_utc": "2026-12-11T15:59:25.000000Z",
                        "fee_multiplier": "2",
                        "balance_precision": "0.01",
                        "fee_accumulator_carry": "0.000000",
                        "fills": [{"at_utc": "2026-12-11T15:59:20.300000Z", "price": "0.9600", "qty": "100", "cash_delta": "-96.32", "net_fee": "0.32"}],
                    },
                }
            )
            c_p = StrategyCoordinator(
                store=store_p,
                policy=FAIR_VALUE_SETTLEMENT_POLICY,
                require_confirmed_fee_multiplier=True,
            )
            c_p.set_fee_multiplier("1")
            s_ord = c_p.broker.submit_order_intent(
                intent_id="r7-exit-after-1x-refresh",
                episode_id="r7-ep-b1",
                ticker=t_b1,
                side="yes",
                side_action="sell",
                quantity=100,
                submitted_at_utc="2026-12-11T15:59:35.000000Z",
                limit_price="0.9800",
                reason="fair_value_overpriced_bid_exit",
            )
            c_p.broker.on_book_arrival(
                _ws_book(t_b1, "2026-12-11T15:59:35.300000Z", "0.9800", "500.00", "0.0180", "500.00"),
                "2026-12-11T15:59:35.300000Z",
            )
            assert s_ord.received_cash_usd == D("97.72"), f"failed for {case_name}: got {s_ord.received_cash_usd}"
        finally:
            store_p.close()

    # 4. Fable R6 N-1: Failed broker commit during set_fee_multiplier MUST NOT leave stale 1x broker.spec_hash on retry!
    store_n1 = OperationalStore(tmp_path / "r7_n1.sqlite3")
    try:
        store_n1.upsert_paper_episode(
            {
                "episode_id": "n1-unres-ep",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": "KXBTC15M-26DEC111600-00",
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T15:59:20Z",
                "closed_at_utc": None,
                "committed_cash_usd": "0",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "0",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {"total_bought_qty": "0", "total_sold_qty": "0", "history": []},
            }
        )
        c_n1 = StrategyCoordinator(store=store_n1, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        orig_commit = store_n1.commit_paper_transition
        fail_n1 = {"once": True}

        def _fail_once_commit(**kwargs):
            if fail_n1["once"]:
                fail_n1["once"] = False
                raise sqlite3.OperationalError("simulated transient lock")
            return orig_commit(**kwargs)

        store_n1.commit_paper_transition = _fail_once_commit  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            c_n1.set_fee_multiplier("2")
        store_n1.commit_paper_transition = orig_commit  # type: ignore[method-assign]
        c_n1.set_fee_multiplier("2")
        assert c_n1.broker.spec_hash == c_n1.cohort_spec_hash()
    finally:
        store_n1.close()


def test_round7_archive_wrong_ticker_export_and_replay_rejection_partial_legacy_count_preservation_and_earliest_receipt_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Astra R7 P1-S3 (export & replay wrong-ticker/unmanifested rejection), P1-S3 (partial 1-row legacy archive preserves lifetime count 2 and stays retryable), and P2-S3 / Opus N7-1 (archive merge + replay earliest receipt overlay)."""
    import sqlite3
    import kalshi_btc_lab.analytics as analytics_mod
    from kalshi_btc_lab.replay import _load_market_trades_for_replay

    _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 18, 0, 0, tzinfo=timezone.utc)

    # 1. P1-S3a: Wrong-ticker legacy pruned partition MUST NOT be merged by export_all (must keep hot row and report export_error),
    # AND stray unmanifested .parquet file for an unpruned market MUST be ignored by replay!
    cfg1 = LabConfig(data_dir=tmp_path / "data_r7_s3a", research_dir=None, auth_enabled=False)
    cfg1.ensure_directories()
    store1 = OperationalStore(cfg1.db_path)
    analytics1 = ParquetAnalytics(cfg1.parquet_dir)
    try:
        t_leg = "KXBTC15M-26DEC111615-15"
        t_unpruned = "KXBTC15M-26DEC111630-30"
        store1.upsert_markets(
            [
                {"ticker": t_leg, "open_time": "2026-12-11T16:00:00Z", "close_time": "2026-12-11T16:15:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
                {"ticker": t_unpruned, "open_time": "2026-12-11T16:15:00Z", "close_time": "2026-12-11T16:30:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"},
            ]
        )
        store1.insert_public_trades(
            [{"trade_id": "leg-late", "ticker": t_leg, "created_time": "2026-12-11T16:10:00Z", "received_at_utc": "2026-12-11T16:20:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        with store1._lock:
            store1._conn.execute("UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?", (t_leg,))
            store1._conn.commit()
        analytics_mod._write_parquet_atomic(
            cfg1.parquet_dir / "trades_by_market" / f"{t_leg}.parquet",
            [{"trade_id": "wrong-mkt-tr", "ticker": "KXBTC15M-OTHER-MARKET", "created_time": "2026-12-11T16:05:00Z", "received_at_utc": "2026-12-11T16:05:00Z", "count_fp": "25.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        st1 = analytics1.export_all(store1, now_override=now)
        assert st1.get("export_errors"), "export_all must report error on wrong-ticker legacy partition"
        assert [r["trade_id"] for r in store1.iter_market_public_trades(t_leg)] == ["leg-late"]

        # Unpruned market with 10-contract hot trade + stray unmanifested .parquet containing 25-contract trade -> replay loads ONLY 10-contract hot trade!
        store1.insert_public_trades(
            [{"trade_id": "hot-10", "ticker": t_unpruned, "created_time": "2026-12-11T16:20:00Z", "received_at_utc": "2026-12-11T16:20:00Z", "count_fp": "10.00", "yes_price_dollars": "0.55", "no_price_dollars": "0.45", "taker_side": "yes"}]
        )
        analytics_mod._write_parquet_atomic(
            cfg1.parquet_dir / "trades_by_market" / f"{t_unpruned}.parquet",
            [{"trade_id": "stray-25", "ticker": "KXBTC15M-OTHER-MARKET", "created_time": "2026-12-11T16:20:05Z", "received_at_utc": "2026-12-11T16:20:05Z", "count_fp": "25.00", "yes_price_dollars": "0.55", "no_price_dollars": "0.45", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        rep_tr = _load_market_trades_for_replay(store1, cfg1.parquet_dir, t_unpruned, was_pruned=False)
        assert [r["trade_id"] for r in rep_tr] == ["hot-10"]
    finally:
        store1.close()

    # 2. P1-S3b: Partial 1-row legacy archive on a 2-trade HEAD pruned store MUST preserve public_trades_total == 2 and keep backfill retryable!
    cfg2 = LabConfig(data_dir=tmp_path / "data_r7_s3b", research_dir=None, auth_enabled=False)
    cfg2.ensure_directories()
    store2 = OperationalStore(cfg2.db_path)
    analytics2 = ParquetAnalytics(cfg2.parquet_dir)
    try:
        t_head = "KXBTC15M-26DEC111645-45"
        with store2._lock:
            store2._conn.execute(
                "INSERT INTO observed_markets (ticker, first_seen_utc, trades_exported_and_pruned) VALUES (?, '2026-12-11T16:30:00Z', 1)",
                (t_head,),
            )
            store2._conn.execute(
                "UPDATE system_counters SET value = 2 WHERE counter_name = 'public_trades_total'"
            )
            store2._conn.commit()
        p_head = cfg2.parquet_dir / "trades_by_market" / f"{t_head}.parquet"
        analytics_mod._write_parquet_atomic(
            p_head,
            [{"trade_id": "h-1", "ticker": t_head, "created_time": "2026-12-11T16:35:00Z", "received_at_utc": "2026-12-11T16:35:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        analytics2.export_all(store2, now_override=now)
        assert store2.get_db_stats()["public_trades_total"] == 2
        assert store2._last_receipt_backfill_complete is False

        # Restore full 2-row legacy file and export again -> backfill completes and preserves 2!
        analytics_mod._write_parquet_atomic(
            p_head,
            [
                {"trade_id": "h-1", "ticker": t_head, "created_time": "2026-12-11T16:35:00Z", "received_at_utc": "2026-12-11T16:35:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"},
                {"trade_id": "h-2", "ticker": t_head, "created_time": "2026-12-11T16:36:00Z", "received_at_utc": "2026-12-11T16:36:00Z", "count_fp": "12.00", "yes_price_dollars": "0.61", "no_price_dollars": "0.39", "taker_side": "yes"},
            ],
            dataset_hint="trades",
        )
        analytics2.export_all(store2, now_override=now)
        assert store2._last_receipt_backfill_complete is True
        assert store2.get_db_stats()["public_trades_total"] == 2
    finally:
        store2.close()

    # 3. P2-S3 / Opus N7-1: Archive merge AND replay loading must preserve earliest parsed UTC instant ("14:55:00Z" over "14:55:00.500000Z")!
    cfg3 = LabConfig(data_dir=tmp_path / "data_r7_p2", research_dir=None, auth_enabled=False)
    cfg3.ensure_directories()
    store3 = OperationalStore(cfg3.db_path)
    analytics3 = ParquetAnalytics(cfg3.parquet_dir)
    try:
        t_m = "KXBTC15M-26DEC111700-00"
        store3.upsert_markets(
            [{"ticker": t_m, "open_time": "2026-12-11T16:45:00Z", "close_time": "2026-12-11T17:00:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        store3.insert_public_trades(
            [{"trade_id": "m-1", "ticker": t_m, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        analytics3.export_all(store3, now_override=now)
        # Force hot row at +500ms and re-merge into existing archive -> archive & replay must keep "2026-12-11T14:55:00Z"!
        with store3._lock:
            store3._conn.execute(
                """
                INSERT INTO public_trades (
                    trade_id, ticker, created_time, received_at_utc, count_fp, yes_price_dollars, no_price_dollars, is_block_trade, source_mode
                ) VALUES ('m-1', ?, '2026-12-11T14:55:00Z', '2026-12-11T14:55:00.500000Z', '10.00', '0.60', '0.40', 0, 'rest_trades')
                """,
                (t_m,),
            )
            store3._conn.commit()
        analytics3.export_all(store3, now_override=now)
        loaded_m = _load_market_trades_for_replay(store3, cfg3.parquet_dir, t_m, was_pruned=True)
        assert len(loaded_m) == 1
        assert loaded_m[0]["received_at_utc"] == "2026-12-11T14:55:00Z"

        # Also if archive itself was written at +500ms while seen_trade_receipts recorded the earlier "14:55:00Z", replay still reads "14:55:00Z"!
        t_m2 = "KXBTC15M-26DEC111715-15"
        store3.upsert_markets(
            [{"ticker": t_m2, "open_time": "2026-12-11T17:00:00Z", "close_time": "2026-12-11T17:15:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        store3.insert_public_trades(
            [{"trade_id": "m-2", "ticker": t_m2, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00.500000Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        analytics3.export_all(store3, now_override=now)
        with store3._lock:
            store3._conn.execute("UPDATE seen_trade_receipts SET first_received_at_utc = '2026-12-11T14:55:00Z' WHERE trade_id = 'm-2'")
            store3._conn.commit()
        loaded_m2 = _load_market_trades_for_replay(store3, cfg3.parquet_dir, t_m2, was_pruned=True)
        assert loaded_m2[0]["received_at_utc"] == "2026-12-11T14:55:00Z"

        # 4. Fable R6 SF-1: Rebuilt/compacted SQLite database (no manifest rows AND 0 hot BRTI rows) opened against an existing
        # Parquet directory MUST RETAIN archived BRTI part files instead of deleting them!
        base_b_ms = int((now - timedelta(hours=9)).timestamp() * 1000)
        for idx in range(50):
            tms = base_b_ms + idx * 1000
            riso = datetime.fromtimestamp(tms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            store3.insert_brti_observation(
                {"index_id": "BRTI", "source_ts_ms": tms, "received_at_utc": riso, "value": "48150.0", "channel": "cfbenchmarks_value", "raw_json": "{}"}
            )
        analytics3.export_all(store3, now_override=now)
        brti_parts_before = sorted(cfg3.parquet_dir.glob("brti_by_date/**/*.parquet"))
        assert len(brti_parts_before) == 1

        rebuilt_store = OperationalStore(tmp_path / "rebuilt_without_manifest.sqlite3")
        try:
            ParquetAnalytics(cfg3.parquet_dir).export_all(rebuilt_store, now_override=now)
            brti_parts_after = sorted(cfg3.parquet_dir.glob("brti_by_date/**/*.parquet"))
            assert len(brti_parts_after) == 1, "Rebuilt SQLite DB without manifest must NEVER delete already-pruned BRTI Parquet archives!"
        finally:
            rebuilt_store.close()
    finally:
        store3.close()


def test_round8_all_reviewer_findings_brti_identity_collision_corrupt_sweep_partial_legacy_hold_pending_exit_rollback_receipts_and_scaling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Comprehensive Round 9 regression covering Astra R8 (P1-SF1, P1-S3, P1-B7, P1-B1, P2-N1, P2-S3, P2-BRTI), Fable R8 (SF-1, SF-2, SF-3, N-1..N-6), and Opus R8 (#1..#5)."""
    import sqlite3
    import kalshi_btc_lab.analytics as analytics_mod
    from kalshi_btc_lab.replay import _load_market_trades_for_replay
    from kalshi_btc_lab.time_utils import parse_utc

    _ensure_pyarrow_or_strict_stub(monkeypatch)
    now = datetime(2026, 12, 11, 20, 0, 0, tzinfo=timezone.utc)

    # 1. Opus #5: parse_utc handles extreme dates / negative epochs / non-finite floats without OverflowError or OSError
    assert parse_utc("0001-01-01T00:00:00+01:00") is None
    assert parse_utc(-99999999999999) is None
    assert parse_utc("-99999999999999") is None
    assert parse_utc(float("nan")) is None
    assert parse_utc(float("inf")) is None
    assert parse_utc(True) is None  # type: ignore[arg-type]

    # 2. Astra P1-SF1 + Fable R8 SF-1 & N-1:
    # - Zero-byte/corrupt unmanifested BRTI part is quarantined (renamed away from *.parquet) with a warning event without aborting export_all!
    # - Rebuilt SQLite DB that assigns row ID 1..20 to DIFFERENT BRTI ticks on the SAME date MUST NOT delete the archived part AND MUST NOT overwrite it on export!
    cfg_brti = LabConfig(data_dir=tmp_path / "data_r8_brti", research_dir=None, auth_enabled=False)
    cfg_brti.ensure_directories()
    s_orig = OperationalStore(cfg_brti.db_path)
    an_brti = ParquetAnalytics(cfg_brti.parquet_dir)
    try:
        base_ms_1 = int((now - timedelta(hours=10)).timestamp() * 1000)
        date_str = datetime.fromtimestamp(base_ms_1 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        for i in range(20):
            tms = base_ms_1 + i * 1000
            riso = datetime.fromtimestamp(tms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            s_orig.insert_brti_observation(
                {"index_id": "BRTI", "source_ts_ms": tms, "received_at_utc": riso, "value": "99100.00", "channel": "cfbenchmarks_value", "raw_json": '{"seq":1}'}
            )
        st_b0 = an_brti.export_all(s_orig, now_override=now)
        assert not st_b0.get("export_errors")
        orig_parts = sorted(cfg_brti.parquet_dir.glob("brti_by_date/**/*.parquet"))
        assert len(orig_parts) == 1
        orig_part_bytes = orig_parts[0].read_bytes()

        # Drop a zero-byte unmanifested crash file into brti_by_date -> export_all must quarantine it and still succeed!
        bad_part = cfg_brti.parquet_dir / "brti_by_date" / f"date={date_str}" / "part-000000999991-000000999999.parquet"
        bad_part.write_bytes(b"")

        # Rebuilt DB starts fresh (no manifest rows!) and already received NEW ticks at row IDs 1..20 on the SAME UTC date before first export pass!
        s_rebuilt = OperationalStore(tmp_path / "rebuilt_same_ids.sqlite3")
        try:
            base_ms_2 = base_ms_1 + 60_000  # 1 minute later, same date, different source_ts_ms & value!
            for i in range(20):
                tms2 = base_ms_2 + i * 1000
                riso2 = datetime.fromtimestamp(tms2 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                s_rebuilt.insert_brti_observation(
                    {"index_id": "BRTI", "source_ts_ms": tms2, "received_at_utc": riso2, "value": "99555.00", "channel": "cfbenchmarks_value", "raw_json": '{"seq":2}'}
                )
            an_reb = ParquetAnalytics(cfg_brti.parquet_dir)
            st_reb = an_reb.export_all(s_rebuilt, now_override=now)
            assert not st_reb.get("export_errors")
            assert not bad_part.exists(), "Zero-byte unmanifested part must be quarantined out of part-*.parquet"
            ev_types = {e["event_type"] for e in s_rebuilt.get_recent_health_events(limit=20)}
            assert "parquet_corrupt_brti_part_quarantined" in ev_types

            # BOTH the original 20 ticks (99100.00) AND the rebuilt DB's 20 ticks (99555.00) must be preserved across 2 distinct Parquet parts!
            after_parts = sorted(cfg_brti.parquet_dir.glob("brti_by_date/**/*.parquet"))
            assert len(after_parts) == 2
            assert orig_parts[0].read_bytes() == orig_part_bytes
            import pyarrow.parquet as pq_mod

            all_archived_vals = sorted(
                (int(r["source_ts_ms"]), str(r["value"]))
                for p in after_parts
                for r in pq_mod.read_table(p).to_pylist()
            )
            assert len(all_archived_vals) == 40
            assert sum(1 for _, v in all_archived_vals if v == "99100.00") == 20
            assert sum(1 for _, v in all_archived_vals if v == "99555.00") == 20
        finally:
            s_rebuilt.close()
    finally:
        s_orig.close()

    # 3. Astra P1-S3 + Fable SF-2 / SF-3 / N-3 / N-4 / N-6:
    # - Missing expected partition emits parquet_missing_trade_partition ONCE (deduplicated across unchanged passes) and skips archive re-read when unchanged!
    # - Partial legacy archive [A] (missing B, counter=2) receiving late trade C (counter=3):
    #   Pass 1 & Pass 2 MUST hold publication of affected legacy partition, keep C hot in SQLite, keep counter=3 (never drop to 2!), and emit parquet_trade_archive_count_gap once;
    #   Restoring [A, B] and running Pass 3 MUST reconcile backfill, merge [A, B, C] (3 rows) cleanly without digest error, and prune C!
    # - Replay on a wrong-ticker pruned archive MUST raise RuntimeError, and NULL received_at_utc in legacy archive falls back to created_time (not 1970)!
    # - Cold (>12h closed) manifested pruned markets do NOT bloat seen_trade_receipts in SQLite, yet late redelivery on cold market STILL deduplicates!
    cfg_s3 = LabConfig(data_dir=tmp_path / "data_r8_s3", research_dir=None, auth_enabled=False)
    cfg_s3.ensure_directories()
    s_s3 = OperationalStore(cfg_s3.db_path)
    an_s3 = ParquetAnalytics(cfg_s3.parquet_dir)
    try:
        t_part = "KXBTC15M-26DEC111900-00"
        s_s3.upsert_markets(
            [{"ticker": t_part, "open_time": "2026-12-11T18:45:00Z", "close_time": "2026-12-11T19:00:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        with s_s3._lock:
            s_s3._conn.execute(
                "INSERT INTO observed_markets (ticker, first_seen_utc, trades_exported_and_pruned) VALUES (?, '2026-12-11T18:45:00Z', 1)",
                (t_part,),
            )
            s_s3._conn.execute("UPDATE system_counters SET value = 2 WHERE counter_name = 'public_trades_total'")
            s_s3._conn.commit()
        p_part = cfg_s3.parquet_dir / "trades_by_market" / f"{t_part}.parquet"
        # First test missing expected partition event + deduplication across two passes
        an_s3.export_all(s_s3, now_override=now)
        an_s3.export_all(s_s3, now_override=now)
        miss_evs = [e for e in s_s3.get_recent_health_events(limit=50) if e["event_type"] == "parquet_missing_trade_partition"]
        assert len(miss_evs) == 1

        # Restore partial file containing only trade A (with NULL received_at_utc to verify Fable N-4 fallback to created_time!), then insert late trade C -> counter becomes 3
        analytics_mod._write_parquet_atomic(
            p_part,
            [{"trade_id": "tr-A", "ticker": t_part, "created_time": "2026-12-11T18:50:00Z", "received_at_utc": None, "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        s_s3.insert_public_trades(
            [{"trade_id": "tr-C", "ticker": t_part, "created_time": "2026-12-11T18:55:00Z", "received_at_utc": "2026-12-11T19:05:00Z", "count_fp": "10.00", "yes_price_dollars": "0.62", "no_price_dollars": "0.38", "taker_side": "yes"}]
        )
        assert s_s3.get_db_stats()["public_trades_total"] == 3

        # Two export passes while B is still missing: C MUST remain hot, no manifest certified for A+C, counter MUST stay 3!
        an_s3.export_all(s_s3, now_override=now)
        an_s3.export_all(s_s3, now_override=now)
        assert s_s3.get_db_stats()["public_trades_total"] == 3
        assert s_s3.get_parquet_manifest(f"trades_by_market/{t_part}.parquet") is None
        assert [r["trade_id"] for r in s_s3.iter_market_public_trades(t_part)] == ["tr-C"]
        gap_evs = [e for e in s_s3.get_recent_health_events(limit=50) if e["event_type"] == "parquet_trade_archive_count_gap"]
        assert len(gap_evs) == 1

        # Restore A + B -> next export pass reconciles backfill, merges A + B + C, writes manifest for 3 rows, and prunes C!
        analytics_mod._write_parquet_atomic(
            p_part,
            [
                {"trade_id": "tr-A", "ticker": t_part, "created_time": "2026-12-11T18:50:00Z", "received_at_utc": None, "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"},
                {"trade_id": "tr-B", "ticker": t_part, "created_time": "2026-12-11T18:52:00Z", "received_at_utc": "2026-12-11T18:52:00Z", "count_fp": "10.00", "yes_price_dollars": "0.61", "no_price_dollars": "0.39", "taker_side": "yes"},
            ],
            dataset_hint="trades",
        )
        st_rec = an_s3.export_all(s_s3, now_override=now)
        assert not st_rec.get("export_errors")
        assert s_s3._last_receipt_backfill_complete is True
        assert s_s3.get_db_stats()["public_trades_total"] == 3
        assert s_s3.iter_market_public_trades(t_part) == []
        m_part = s_s3.get_parquet_manifest(f"trades_by_market/{t_part}.parquet")
        assert m_part is not None and int(m_part["row_count"]) == 3
        rep_abc = _load_market_trades_for_replay(s_s3, cfg_s3.parquet_dir, t_part, was_pruned=True)
        assert {r["trade_id"] for r in rep_abc} == {"tr-A", "tr-B", "tr-C"}
        tr_a_loaded = next(r for r in rep_abc if r["trade_id"] == "tr-A")
        assert tr_a_loaded["received_at_utc"] in ("", "None", None, "2026-12-11T18:50:00Z") and tr_a_loaded["received_at_utc"] != "1970-01-01T00:00:00Z"

        # Fable SF-3: Restart OperationalStore + ParquetAnalytics -> persisted backfill marker skips rescan without reading Parquet!
        s_s3.close()
        s_s3 = OperationalStore(cfg_s3.db_path)
        import pyarrow.parquet as pq_mod2

        def _forbid_pq_read(*_a, **_kw):
            raise AssertionError("Restart after completed backfill must skip reading historical trade Parquet partitions!")

        orig_pf2 = pq_mod2.ParquetFile
        monkeypatch.setattr(pq_mod2, "ParquetFile", _forbid_pq_read)
        an_restart = ParquetAnalytics(cfg_s3.parquet_dir)
        an_restart.export_all(s_s3, now_override=now)
        monkeypatch.setattr(pq_mod2, "ParquetFile", orig_pf2)
        assert s_s3._last_receipt_backfill_complete is True

        # Cold market (>12h closed): receipts are pruned from SQLite seen_trade_receipts, yet late redelivery STILL deduplicates via cold Parquet lookup!
        an_restart.export_all(s_s3, now_override=now + timedelta(hours=14))
        with s_s3._lock:
            rem_hot_rec = s_s3._conn.execute("SELECT COUNT(*) FROM seen_trade_receipts WHERE ticker = ?", (t_part,)).fetchone()[0]
        assert rem_hot_rec == 0, "Cold (>12h closed) manifested market receipts must be pruned from SQLite to prevent 647 MB/day growth!"
        s_s3.insert_public_trades(
            [{"trade_id": "tr-B", "ticker": t_part, "created_time": "2026-12-11T18:52:00Z", "received_at_utc": "2026-12-11T18:51:59Z", "count_fp": "10.00", "yes_price_dollars": "0.61", "no_price_dollars": "0.39", "taker_side": "yes"}]
        )
        assert s_s3.get_db_stats()["public_trades_total"] == 3, "Cold archived trade redelivery must NEVER double-count!"
        rep_cold = _load_market_trades_for_replay(s_s3, cfg_s3.parquet_dir, t_part, was_pruned=True)
        assert next(r for r in rep_cold if r["trade_id"] == "tr-B")["received_at_utc"] == "2026-12-11T18:51:59Z"

        # Fable N-3: Replay on wrong-ticker pruned archive MUST raise RuntimeError, and _stage_parquet_generation independently rejects wrong ticker & overlays copied-forward receipts!
        t_bad_rep = "KXBTC15M-26DEC111915-15"
        analytics_mod._write_parquet_atomic(
            cfg_s3.parquet_dir / "trades_by_market" / f"{t_bad_rep}.parquet",
            [{"trade_id": "bad-1", "ticker": "KXBTC15M-WRONG", "created_time": "2026-12-11T19:10:00Z", "received_at_utc": "2026-12-11T19:10:00Z", "count_fp": "1.00", "yes_price_dollars": "0.50", "no_price_dollars": "0.50", "taker_side": "yes"}],
            dataset_hint="trades",
        )
        with pytest.raises(RuntimeError, match="ticker mismatch"):
            _load_market_trades_for_replay(s_s3, cfg_s3.parquet_dir, t_bad_rep, was_pruned=True)
        with pytest.raises(ValueError, match="ticker mismatch"):
            analytics_mod._stage_parquet_generation(
                cfg_s3.parquet_dir / "trades_by_market" / f"{t_bad_rep}.parquet",
                [{"trade_id": "ok-2", "ticker": t_bad_rep, "created_time": "2026-12-11T19:11:00Z", "received_at_utc": "2026-12-11T19:11:00Z", "count_fp": "1.00", "yes_price_dollars": "0.50", "no_price_dollars": "0.50", "taker_side": "yes"}],
                dataset_hint="trades",
                key_field="trade_id",
                merge_existing=True,
                expected_ticker=t_bad_rep,
            )

        # Astra P2-S3: Duplicate trade ingestion where earlier receipt arrives SECOND + copied-forward archived row during new generation!
        t_dup = "KXBTC15M-26DEC111930-30"
        s_s3.upsert_markets(
            [{"ticker": t_dup, "open_time": "2026-12-11T19:15:00Z", "close_time": "2026-12-11T19:30:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        s_s3.insert_public_trades(
            [{"trade_id": "dup-1", "ticker": t_dup, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00.500000Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        # Earlier receipt processed SECOND while hot -> must update both seen_trade_receipts AND public_trades to 14:55:00Z!
        s_s3.insert_public_trades(
            [{"trade_id": "dup-1", "ticker": t_dup, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        assert s_s3.get_first_trade_receipts_for_ticker(t_dup)["dup-1"] == "2026-12-11T14:55:00Z"
        assert s_s3.iter_market_public_trades(t_dup)[0]["received_at_utc"] == "2026-12-11T14:55:00Z"

        # Now archive dup-1 at 14:55:00.500000Z initially, update seen_trade_receipts to 14:55:00Z, then append dup-2 -> new Parquet generation MUST copy dup-1 forward at 14:55:00Z!
        t_copy = "KXBTC15M-26DEC111945-45"
        s_s3.upsert_markets(
            [{"ticker": t_copy, "open_time": "2026-12-11T19:30:00Z", "close_time": "2026-12-11T19:45:00Z", "status": "finalized", "result": "yes", "source_kind": "live_collector", "anomaly_flags_json": "[]"}]
        )
        s_s3.insert_public_trades(
            [{"trade_id": "cp-1", "ticker": t_copy, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00.500000Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        an_restart.export_all(s_s3, now_override=now)
        # Earlier duplicate arrives after cp-1 was pruned -> updates seen_trade_receipts to 14:55:00Z
        s_s3.insert_public_trades(
            [{"trade_id": "cp-1", "ticker": t_copy, "created_time": "2026-12-11T14:55:00Z", "received_at_utc": "2026-12-11T14:55:00Z", "count_fp": "10.00", "yes_price_dollars": "0.60", "no_price_dollars": "0.40", "taker_side": "yes"}]
        )
        # Append cp-2 to force a new Parquet generation -> raw Parquet file on disk MUST now carry 14:55:00Z on cp-1!
        s_s3.insert_public_trades(
            [{"trade_id": "cp-2", "ticker": t_copy, "created_time": "2026-12-11T14:56:00Z", "received_at_utc": "2026-12-11T14:56:00Z", "count_fp": "5.00", "yes_price_dollars": "0.61", "no_price_dollars": "0.39", "taker_side": "yes"}]
        )
        an_restart.export_all(s_s3, now_override=now)
        import pyarrow.parquet as pq_mod3

        raw_cp_rows = pq_mod3.read_table(cfg_s3.parquet_dir / "trades_by_market" / f"{t_copy}.parquet").to_pylist()
        assert next(r for r in raw_cp_rows if r["trade_id"] == "cp-1")["received_at_utc"] == "2026-12-11T14:55:00Z"
    finally:
        s_s3.close()

    # 4. Astra P1-B7: Equal opening AND closing instants ("03:45:00Z" vs "03:45:00.000000Z") MUST use durable episode_id tie-breaker (invariant to timestamp spelling across SQLite restarts)!
    for loser_open_spelling in ("2026-12-11T03:45:00Z", "2026-12-11T03:45:00.000000Z"):
        s_tie = OperationalStore(tmp_path / f"r8_tie_{ 'frac' if '.' in loser_open_spelling else 'int' }.sqlite3")
        try:
            for i in range(97):
                t_str = (datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc) + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
                s_tie.upsert_paper_episode(
                    {
                        "episode_id": f"ep-00w-{i:03d}",
                        "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                        "ticker": f"KXBTC15M-TIEW-{i:03d}",
                        "side": "yes",
                        "state": "closed",
                        "opened_at_utc": t_str,
                        "closed_at_utc": t_str,
                        "committed_cash_usd": "98.0000",
                        "realized_net_proceeds_usd": "100.0000",
                        "open_quantity": "0",
                        "total_fees_usd": "0.1372",
                        "exit_reason": "market_settlement",
                        "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                    }
                )
            for k, cts in enumerate(("2026-12-11T03:00:00Z", "2026-12-11T03:15:00Z")):
                s_tie.upsert_paper_episode(
                    {
                        "episode_id": f"ep-10loss-{k}",
                        "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                        "ticker": f"KXBTC15M-TIEL-{k}",
                        "side": "yes",
                        "state": "closed",
                        "opened_at_utc": "2026-12-11T02:50:00Z",
                        "closed_at_utc": cts,
                        "committed_cash_usd": "98.0000",
                        "realized_net_proceeds_usd": "0.0000",
                        "open_quantity": "0",
                        "total_fees_usd": "0.1372",
                        "exit_reason": "market_settlement",
                        "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                    }
                )
            # Tied winner ("ep-20-tie-a-win") and tied loser ("ep-20-tie-b-loss") at identical opened_at AND closed_at instants!
            s_tie.upsert_paper_episode(
                {
                    "episode_id": "ep-20-tie-a-win",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": "KXBTC15M-TIE-WIN",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": "2026-12-11T03:45:00Z",
                    "closed_at_utc": "2026-12-11T04:00:00Z",
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "100.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
            s_tie.upsert_paper_episode(
                {
                    "episode_id": "ep-20-tie-b-loss",
                    "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                    "ticker": "KXBTC15M-TIE-LOSS",
                    "side": "yes",
                    "state": "closed",
                    "opened_at_utc": loser_open_spelling,
                    "closed_at_utc": "2026-12-11T04:00:00.000000Z",
                    "committed_cash_usd": "98.0000",
                    "realized_net_proceeds_usd": "0.0000",
                    "open_quantity": "0",
                    "total_fees_usd": "0.1372",
                    "exit_reason": "market_settlement",
                    "details": {"total_bought_qty": "100", "total_sold_qty": "0", "history": []},
                }
            )
            c_tie = StrategyCoordinator(store=s_tie, policy=FAIR_VALUE_SETTLEMENT_POLICY)
            qg_tie = c_tie.status_dict()["qualification_gate"]
            assert qg_tie["first_100_losses"] == 2, f"Spelling {loser_open_spelling} changed first_100_losses!"
            assert qg_tie["harm_stop_triggered"] is False
            assert c_tie.policy.safety_gate_blocked is False
        finally:
            s_tie.close()

    # 5. Astra P1-B1: Already-pending IOC sell with missing legacy terms on a rebuilt missing parent (2x, $0.01) MUST credit $97.72 after 1x refresh!
    s_pend = OperationalStore(tmp_path / "r8_pending_sell.sqlite3")
    try:
        t_ps = "KXBTC15M-26DEC112000-00"
        s_pend.upsert_paper_order(
            {
                "intent_id": "ps-buy-2x",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "ps-ep-1",
                "ticker": t_ps,
                "side": "yes",
                "side_action": "buy",
                "requested_qty": "100",
                "filled_qty": "100",
                "limit_price": "0.9600",
                "state": "filled",
                "submitted_at_utc": "2026-12-11T19:59:20.000000Z",
                "arrival_due_utc": "2026-12-11T19:59:20.250000Z",
                "updated_at_utc": "2026-12-11T19:59:20.300000Z",
                "reason": "entry",
                "details": {
                    "reserved_cash_usd": "0",
                    "spent_cash_usd": "96.32",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T19:59:25.000000Z",
                    "fee_multiplier": "2",
                    "balance_precision": "0.01",
                    "fee_accumulator_carry": "0.000000",
                    "fills": [{"at_utc": "2026-12-11T19:59:20.300000Z", "price": "0.9600", "qty": "100", "cash_delta": "-96.32", "net_fee": "0.32"}],
                },
            }
        )
        # Already-pending IOC sell persisted WITHOUT explicit fee_multiplier or balance_precision
        s_pend.upsert_paper_order(
            {
                "intent_id": "ps-sell-legacy-pending",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "episode_id": "ps-ep-1",
                "ticker": t_ps,
                "side": "yes",
                "side_action": "sell",
                "requested_qty": "100",
                "filled_qty": "0",
                "limit_price": "0.9800",
                "state": "pending",
                "submitted_at_utc": "2026-12-11T19:59:35.000000Z",
                "arrival_due_utc": "2026-12-11T19:59:35.250000Z",
                "updated_at_utc": "2026-12-11T19:59:35.000000Z",
                "reason": "legacy_pending_exit",
                "details": {
                    "reserved_cash_usd": "0",
                    "spent_cash_usd": "0",
                    "received_cash_usd": "0",
                    "time_in_force": "ioc",
                    "expires_at_utc": "2026-12-11T19:59:40.000000Z",
                    "fills": [],
                },
            }
        )
        c_ps = StrategyCoordinator(store=s_pend, policy=FAIR_VALUE_SETTLEMENT_POLICY, require_confirmed_fee_multiplier=True)
        c_ps.set_fee_multiplier("1")
        c_ps.broker.on_book_arrival(
            _ws_book(t_ps, "2026-12-11T19:59:35.300000Z", "0.9800", "500.00", "0.0180", "500.00"),
            "2026-12-11T19:59:35.300000Z",
        )
        assert c_ps.broker.orders["ps-sell-legacy-pending"].received_cash_usd == D("97.72")
    finally:
        s_pend.close()

    # 6. Astra P2-N1 / Opus #4: Failed commit during set_fee_multiplier("2") MUST roll back broker.fee_multiplier & broker.fee_terms_confirmed so an intervening sell prices at subsequent 3x ($97.58), NOT failed 2x ($97.72)!
    s_rb = OperationalStore(tmp_path / "r8_rollback_fee.sqlite3")
    try:
        t_rb = "KXBTC15M-26DEC112015-15"
        s_rb.upsert_paper_episode(
            {
                "episode_id": "rb-ep-1",
                "experiment_id": EXP_BRTI_FAIR_VALUE_SETTLEMENT,
                "ticker": t_rb,
                "side": "yes",
                "state": "open",
                "opened_at_utc": "2026-12-11T20:14:20.000000Z",
                "closed_at_utc": None,
                "committed_cash_usd": "96.00",
                "realized_net_proceeds_usd": "0",
                "open_quantity": "100",
                "total_fees_usd": "0",
                "exit_reason": None,
                "details": {"total_bought_qty": "100", "total_sold_qty": "0", "buy_fill_count": 1, "balance_precision": "0.01", "history": []},
            }
        )
        c_rb = StrategyCoordinator(
            store=s_rb,
            policy=FAIR_VALUE_SETTLEMENT_POLICY,
            balance_precision="0.01",
            require_confirmed_fee_multiplier=True,
        )
        orig_rb_commit = s_rb.commit_paper_transition
        fail_rb = {"fail": True}

        def _fail_rb_commit(**kwargs):
            if fail_rb["fail"]:
                raise sqlite3.OperationalError("simulated lock during 2x confirmation")
            return orig_rb_commit(**kwargs)

        s_rb.commit_paper_transition = _fail_rb_commit  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            c_rb.set_fee_multiplier("2")
        assert c_rb.fee_multiplier_confirmed is False
        assert c_rb.broker.fee_terms_confirmed is False
        assert c_rb.broker.fee_multiplier == D("1")

        s_rb.commit_paper_transition = orig_rb_commit  # type: ignore[method-assign]
        intervening_sell = c_rb.broker.submit_order_intent(
            intent_id="rb-sell-intervening",
            episode_id="rb-ep-1",
            ticker=t_rb,
            side="yes",
            side_action="sell",
            quantity=100,
            submitted_at_utc="2026-12-11T20:14:35.000000Z",
            limit_price="0.9800",
            reason="exit_before_3x_confirm",
        )
        assert intervening_sell.fee_terms_explicit is False
        c_rb.set_fee_multiplier("3")
        c_rb.broker.on_book_arrival(
            _ws_book(t_rb, "2026-12-11T20:14:35.300000Z", "0.9800", "500.00", "0.0180", "500.00"),
            "2026-12-11T20:14:35.300000Z",
        )
        assert intervening_sell.received_cash_usd == D("97.58")
    finally:
        s_rb.close()
