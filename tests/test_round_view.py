"""Synthetic data only. Round display reads existing feeds and never opens an exchange connection."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.fair_value import BrtiRingBuffer
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.round_view import round_snapshot
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso
from kalshi_btc_lab.web import create_app

OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
TICKER = "KXBTC15M-26DEC190015-15"


def at(seconds):
    return OPEN + timedelta(seconds=seconds)


def ms(seconds):
    return int(at(seconds).timestamp() * 1000)


@pytest.fixture
def feed():
    market = dict(ticker=TICKER, status="active", open_time=utc_iso(OPEN), close_time=utc_iso(at(900)),
                  floor_strike="47000.01")
    book = OrderBookState(ticker=TICKER, source_mode="ws_stream", local_received_at_utc=utc_iso(at(100)),
                          exchange_ts_ms=ms(100), yes_bids={Decimal("0.605"): Decimal(8)},
                          no_bids={Decimal("0.38"): Decimal(10)})
    ring = BrtiRingBuffer()
    for seconds in (-1, 0, 3, 86, 100, 102):
        assert ring.append(source_ts_ms=ms(seconds), received_at_utc=utc_iso(at(seconds + 0.1)),
                           value=47000 + seconds, avg_60s_value=46999, avg_60s_window_size=60)
    return SimpleNamespace(active_market=market), SimpleNamespace(
        is_connected=True, books={TICKER: book}, brti_ring=ring, latest_brti={"value": 47100})


def test_current_round_boundaries_gaps_and_ask_units(feed):
    collector, adapter = feed
    view = round_snapshot(collector, adapter, at(101))
    assert view["market"] == {"open": ms(0), "close": ms(900), "ticker": TICKER, "target": 47000.01}
    assert view["points"] == [[ms(t), 47000 + t] for t in (0, 3, 86, 100)]
    assert view["price"] == {"at": ms(100), "value": 47100, "average": 46999}
    assert view["asks"] == {"at": ms(100), "yes": 62, "no": 39.5}
    assert round_snapshot(*feed, at(100))["points"][-1][0] == ms(86)  # not received yet
    assert round_snapshot(*feed, at(101), ms(99))["points"] == view["points"][-2:]
    assert round_snapshot(*feed, at(101), ms(-1))["points"] == view["points"]
    assert round_snapshot(*feed, at(101), ms(110))["points"] == view["points"]
    assert round_snapshot(*feed, at(0))["points"] == []
    assert round_snapshot(*feed, at(-1))["market"] is None
    assert round_snapshot(*feed, at(900))["market"] is None
    assert round_snapshot(None, None, OPEN)["market"] is None
    collector.active_market.update(open_time=utc_iso(at(900)), close_time=utc_iso(at(1800)), ticker="KXBTC15M-NEXT-30")
    next_round = round_snapshot(*feed, at(900), ms(899))
    assert next_round["points"] == [] and next_round["price"] is None and next_round["asks"] is None


def test_old_or_unavailable_data_is_never_shown_as_current(feed):
    collector, adapter = feed
    assert round_snapshot(*feed, at(107))["price"] is None
    assert round_snapshot(*feed, at(104))["asks"] is None
    adapter.is_connected = False
    view = round_snapshot(*feed, at(101))
    assert view["points"] and view["asks"] is None and view["price"] is None
    adapter.is_connected = True
    adapter.latest_brti = None
    assert round_snapshot(*feed, at(101))["price"] is None
    collector.active_market.update(floor_strike="NaN")
    view = round_snapshot(collector, None, at(101))
    assert view["market"]["target"] is None and view["points"] == [] and view["asks"] is None
    collector.active_market.update(floor_strike=None, cap_strike="46789.50")
    assert round_snapshot(*feed, at(101))["market"]["target"] == 46789.50
    collector.active_market.update(status="closed")
    assert round_snapshot(*feed, at(101))["market"] is None


@pytest.mark.parametrize("changes", [
    {"exchange_ts_ms": ms(90)}, {"degraded_gap_detected": True}, {"ticker": "KXBTC15M-OLD-00"},
    {"no_bids": {Decimal("0.50"): Decimal(4)}}, {"local_received_at_utc": utc_iso(at(102))},
])
def test_invalid_book_does_not_hide_index_price(feed, changes):
    for name, value in changes.items():
        setattr(feed[1].books[TICKER], name, value)
    view = round_snapshot(*feed, at(101))
    assert view["price"]["value"] == 47100 and view["asks"] is None


def test_round_dashboard_and_standalone_window(tmp_path, feed, monkeypatch):
    monkeypatch.setattr("kalshi_btc_lab.web.utc_now", lambda: at(101))
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        app = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir),
                         collector=feed[0], ws_adapter=feed[1])
        client = app.test_client()
        home = client.get("/").get_data(as_text=True)
        assert home.count('id="round-tile"') == 1
        assert home.index('id="quiet-results"') < home.index('id="round-tile"') < home.index('id="quiet-choice"')
        assert 'href="/round"' in home
        pop = client.get("/round").get_data(as_text=True)
        assert 'id="round-tile"' in pop and '/static/round.js' in pop
        assert 'id="round-pop"' not in pop and "dashboard.js" not in pop and "practice.js" not in pop
        path = "/api/current-round"
        assert client.get(path).get_json()["market"]["ticker"] == TICKER
        assert len(client.get(path + "?since_ms=" + str(ms(100))).get_json()["points"]) == 2
        assert client.post(path).status_code == 405
        assert client.get(path).headers["Cache-Control"] == "no-store"
    finally:
        store.close()
