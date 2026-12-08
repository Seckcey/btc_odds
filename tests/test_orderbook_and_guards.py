"""Verification tests for complementary quotes, WebSocket seq/gap recovery, and transport safety guards."""

from decimal import Decimal
import json
from pathlib import Path
import pytest

from kalshi_btc_lab.collectors.kalshi_http import allowed_kalshi_url
from kalshi_btc_lab.collectors.ws_adapter import KalshiWebSocketAdapter, parse_cfbenchmarks_value_message
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter

D = Decimal


def test_complementary_yes_no_ask_derivation() -> None:
    payload = {
        "orderbook_fp": {
            "yes_dollars": [["0.5400", "200.00"], ["0.5500", "150.00"]],
            "no_dollars": [["0.4300", "300.00"], ["0.4400", "120.00"]],
        }
    }
    book = OrderBookState.from_rest_payload(
        "KXBTC15M-26DEC011800-00",
        payload,
        received_at_utc="2026-12-01T22:50:00Z",
    )
    assert book.is_usable is True
    assert book.crossed_book is False
    assert book.exchange_ts_ms is None

    # YES ask = 1 - NO bid = 1 - 0.4400 = 0.5600 (size 120.00)
    assert book.bids_descending("yes") == [(D("0.5500"), D("150.00")), (D("0.5400"), D("200.00"))]
    assert book.asks_ascending("yes") == [(D("0.5600"), D("120.00")), (D("0.5700"), D("300.00"))]
    # NO ask = 1 - YES bid = 1 - 0.5500 = 0.4500 (size 150.00)
    assert book.asks_ascending("no") == [(D("0.4500"), D("150.00")), (D("0.4600"), D("200.00"))]


def test_ws_snapshot_delta_duplicate_and_sequence_gap_recovery() -> None:
    book = OrderBookState(ticker="KXBTC15M-26DEC011800-00")
    book.apply_ws_snapshot(
        {
            "market_ticker": "KXBTC15M-26DEC011800-00",
            "clock": 100,
            "yes_dollars_fp": [["0.5000", "100.00"]],
            "no_dollars_fp": [["0.4800", "80.00"]],
        },
        seq=1,
        received_at_utc="2026-12-01T22:50:00Z",
    )
    assert book.is_usable

    # Contiguous delta seq=2
    ok = book.apply_ws_delta(
        {
            "market_ticker": "KXBTC15M-26DEC011800-00",
            "clock": 101,
            "side": "yes",
            "price_dollars": "0.5000",
            "delta_fp": "-25.00",
            "ts_ms": 1796165400100,
        },
        seq=2,
        received_at_utc="2026-12-01T22:50:00.100Z",
    )
    assert ok is True
    assert book.bids_descending("yes") == [(D("0.5000"), D("75.00"))]

    # Duplicate seq=2 must be ignored idempotently
    ok_dup = book.apply_ws_delta(
        {
            "market_ticker": "KXBTC15M-26DEC011800-00",
            "clock": 101,
            "side": "yes",
            "price_dollars": "0.5000",
            "delta_fp": "-25.00",
        },
        seq=2,
        received_at_utc="2026-12-01T22:50:00.101Z",
    )
    assert ok_dup is True
    assert book.bids_descending("yes") == [(D("0.5000"), D("75.00"))]

    # Sequence gap (seq=4 skipping 3) invalidates the book until fresh snapshot
    ok_gap = book.apply_ws_delta(
        {
            "market_ticker": "KXBTC15M-26DEC011800-00",
            "clock": 105,
            "side": "yes",
            "price_dollars": "0.5000",
            "delta_fp": "-50.00",
        },
        seq=4,
        received_at_utc="2026-12-01T22:50:01Z",
    )
    assert ok_gap is False
    assert book.degraded_gap_detected is True
    assert book.is_usable is False

    # Subsequent snapshot clears degraded state
    book.apply_ws_snapshot(
        {
            "market_ticker": "KXBTC15M-26DEC011800-00",
            "clock": 106,
            "yes_dollars_fp": [["0.5100", "90.00"]],
            "no_dollars_fp": [["0.4800", "80.00"]],
        },
        seq=5,
        received_at_utc="2026-12-01T22:50:02Z",
    )
    assert book.degraded_gap_detected is False
    assert book.is_usable is True
    assert book.bids_descending("yes") == [(D("0.5100"), D("90.00"))]


def test_cfbenchmarks_brti_averages_remain_distinct() -> None:
    sample = {
        "type": "cfbenchmarks_value",
        "sid": 1,
        "seq": 42,
        "msg": {
            "index_id": "BRTI",
            "received_at": 1710000000123,
            "data": json.dumps({"type": "value", "id": "BRTI", "time": 1710000000123, "value": "68000.12"}),
            "avg_60s_data": {"value": "68000.12000000", "window_size": 3},
            "last_60s_windowed_average_15min": {"value": "68000.23000000", "window_size": 14},
        },
    }
    parsed = parse_cfbenchmarks_value_message(sample, received_at_utc="2026-12-01T22:59:14Z")
    assert parsed["index_id"] == "BRTI"
    assert parsed["value"] == "68000.12"
    assert parsed["avg_60s_value"] == "68000.12000000"
    assert parsed["avg_60s_window_size"] == 3
    assert parsed["final_15m_avg_value"] == "68000.23000000"
    assert parsed["final_15m_window_size"] == 14


def test_kalshi_only_and_readonly_safety_guards() -> None:
    assert allowed_kalshi_url("https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M")
    assert allowed_kalshi_url(
        "https://external-api.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC15M&status=open"
    )
    assert allowed_kalshi_url(
        "https://external-api.kalshi.com/trade-api/v2/markets/KXBTC15M-26DEC011800-00/orderbook?depth=0"
    )
    assert allowed_kalshi_url(
        "https://external-api.kalshi.com/trade-api/v2/markets/trades?ticker=KXBTC15M-26DEC011800-00&limit=100"
    )

    # Disallowed URLs: outside exchanges, other series, portfolio/order endpoints, http scheme
    assert not allowed_kalshi_url("https://api.exchange.coinbase.com/products/BTC-USD/ticker")
    assert not allowed_kalshi_url("https://external-api.kalshi.com/trade-api/v2/portfolio/orders")
    assert not allowed_kalshi_url(
        "https://external-api.kalshi.com/trade-api/v2/markets?series_ticker=KXETH15M&status=open"
    )
    assert not allowed_kalshi_url(
        "https://external-api.kalshi.com/trade-api/v2/markets/KXETH15M-26DEC011800-00/orderbook"
    )
    assert not allowed_kalshi_url("http://external-api.kalshi.com/trade-api/v2/series/KXBTC15M")

    with pytest.raises(ValueError):
        LabConfig(execution_mode="live", auth_enabled=False)
    with pytest.raises(ValueError):
        LabConfig(series_ticker="KXETH15M", auth_enabled=False)
    with pytest.raises(ValueError):
        LabConfig(kalshi_api_base="https://api.exchange.coinbase.com", auth_enabled=False)


def test_ws_adapter_dual_channel_rotation_pruning_and_iso_trade_timestamps(tmp_path: Path) -> None:
    cfg = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "ws-rot-sess")
    try:
        adapter = KalshiWebSocketAdapter(config=cfg, store=store, raw_writer=raw, session_id="ws-rot-sess")
        t_old = "KXBTC15M-26DEC081345-45"
        t_new = "KXBTC15M-26DEC081400-00"
        adapter.active_tickers = {t_old}

        # 1. Kalshi sends distinct sids per channel
        adapter.handle_ws_message(json.dumps({"type": "subscribed", "sid": 1, "msg": {"channel": "orderbook_delta"}}))
        adapter.handle_ws_message(json.dumps({"type": "subscribed", "sid": 2, "msg": {"channel": "trade"}}))
        adapter.handle_ws_message(json.dumps({"type": "subscribed", "sid": 3, "msg": {"channel": "cfbenchmarks_value"}}))
        assert adapter.orderbook_sid == 1
        assert adapter.trade_sid == 2
        assert adapter.brti_sid == 3

        # 2. Snapshot populates book for t_old; trade with integer ts/ts_ms normalizes to canonical ISO-8601 UTC
        adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_snapshot",
                    "sid": 1,
                    "seq": 1,
                    "msg": {"market_ticker": t_old, "yes_dollars_fp": [["0.5000", "100.00"]], "no_dollars_fp": [["0.4900", "100.00"]]},
                }
            ),
            received_at_utc="2026-12-08T18:31:20.714000Z",
        )
        assert t_old in adapter.books

        adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "trade",
                    "sid": 2,
                    "seq": 1,
                    "msg": {
                        "trade_id": "ws-tr-1",
                        "market_ticker": t_old,
                        "yes_price_dollars": "0.5000",
                        "no_price_dollars": "0.5000",
                        "count_fp": "7.58",
                        "taker_side": "yes",
                        "ts": 1796754680,
                        "ts_ms": 1796754680733,
                    },
                }
            ),
            received_at_utc="2026-12-08T18:31:20.811000Z",
        )
        stored_trades = store.get_recent_trades(ticker=t_old, limit=5)
        assert len(stored_trades) == 1
        assert stored_trades[0]["created_time"] == "2026-12-08T18:31:20.733000Z"

        # 3. BRTI tick caches in-memory and in SQLite
        adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "cfbenchmarks_value",
                    "sid": 3,
                    "seq": 1,
                    "msg": {
                        "index_id": "BRTI",
                        "received_at": 1796754681028,
                        "data": json.dumps({"type": "value", "time": 1796754681000, "id": "BRTI", "value": "47450.50"}),
                        "avg_60s_data": {"value": "47440.25000000", "window_size": 60},
                    },
                }
            ),
            received_at_utc="2026-12-08T18:31:21.072000Z",
        )
        assert adapter.latest_brti is not None
        assert adapter.latest_brti["value"] == "47450.50"
        db_brti = store.get_latest_brti_observation()
        assert db_brti is not None
        assert db_brti["value"] == "47450.50"

        # 4. 15m rotation deletes expired market and adds new market on BOTH orderbook_sid (1) and trade_sid (2)
        cmds = adapter.build_rotation_commands(t_new)
        assert len(cmds) == 4
        assert [(c["params"]["sid"], c["params"]["action"], c["params"]["market_tickers"]) for c in cmds] == [
            (1, "delete_markets", [t_old]),
            (1, "add_markets", [t_new]),
            (2, "delete_markets", [t_old]),
            (2, "add_markets", [t_new]),
        ]
        assert t_old not in adapter.books
        assert adapter.active_tickers == {t_new}

        # Stale in-flight delta for deleted t_old must not emit a get_snapshot recovery command
        stale_recovery = adapter.handle_ws_message(
            json.dumps(
                {
                    "type": "orderbook_delta",
                    "sid": 1,
                    "seq": 99,
                    "msg": {"market_ticker": t_old, "side": "yes", "price_dollars": "0.5000", "delta_fp": "-1.00"},
                }
            )
        )
        assert stale_recovery is None
    finally:
        store.close()

