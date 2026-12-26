"""Synthetic receipts, balances, deadlines, official outcomes and isolation."""

from datetime import datetime, timedelta, UTC
from decimal import Decimal as D
import json
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, net_buy_cost
from kalshi_btc_lab.quiet import Account, RECIPES, ORIGINAL
from kalshi_btc_lab.quiet_worker import Round, Tape, open_reader, current_market, publish, settle_open
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso
from kalshi_btc_lab.walk_forward import build_causal_window_ticks, _evaluate_spec_entry
from kalshi_btc_lab.web import create_app

OPEN = datetime(2026, 12, 19, 2, tzinfo=UTC)
MARKET = dict(ticker="KXBTC15M-26DEC182115-15", open_time=utc_iso(OPEN),
              close_time=utc_iso(OPEN + timedelta(minutes=15)), price_ranges=DEFAULT_TAPERED_PRICE_RANGES)


def snap(sec, bid=".919", ask=".920", size="500"):
    ts = OPEN + timedelta(seconds=sec)
    return dict(session_id="synthetic", received_at_utc=utc_iso(ts), batch_eval_boundary=True,
                l2_clear_gen=1, ticker_active=True, eval_fee_confirmed=True, eval_fee_multiplier="1",
                ws_message=dict(type="orderbook_snapshot", sid=1, seq=int(sec * 1000), sending_ts_ms=int(ts.timestamp()*1000),
                                msg=dict(market_ticker=MARKET["ticker"], yes_dollars_fp=[[bid, "500"]],
                                         no_dollars_fp=[[str(1-D(ask)), size]])))


@pytest.fixture
def practice(tmp_path):
    s = OperationalStore(tmp_path / "test.sqlite3")
    try:
        yield s, Round(MARKET, [Account(r, s, OPEN) for r in RECIPES])
    finally:
        s.close()


def tick(r, sec, **kwargs):
    return r.consume(snap(sec, **kwargs), OPEN + timedelta(seconds=sec))


def test_reader_publishes_last_boundary_even_within_40ms(tmp_path, monkeypatch):
    folder = tmp_path / f"date={OPEN.date()}" / f"market={MARKET['ticker']}"
    folder.mkdir(parents=True)
    path, dest = folder / "orderbook_ws.jsonl", tmp_path / "latest.json"
    tape, r = Tape(), Round(MARKET, [])
    for second in range(157,180):
        tick(r, second)
    clock = [OPEN + timedelta(seconds=180)]
    monkeypatch.setattr("kalshi_btc_lab.quiet_worker.utc_now", lambda: clock[0])
    try:
        path.write_text(json.dumps(snap(180)) + "\n")
        tape.drain(r, tmp_path, dest)
        assert json.loads(dest.read_text())["entry"]["side"] == "yes"
        clock[0] += timedelta(milliseconds=40)
        with path.open("a") as out:
            out.write(json.dumps(snap(180.04, bid=".59", ask=".60")) + "\n")
        tape.drain(r, tmp_path, dest)
        assert json.loads(dest.read_text())["entry"] is None
        clock[0] += timedelta(milliseconds=10)
        with path.open("a") as out:
            out.write(json.dumps(dict(snap(180.05), eval_fee_confirmed=False)) + "\n")
        tape.drain(r, tmp_path, dest)
        assert json.loads(dest.read_text()) == {"gap": True}
        clock[0] = OPEN.replace(hour=0) + timedelta(days=1)
        tape.drain(r, tmp_path, dest)
        assert tape.path == path and r.gaps == 0
    finally:
        tape.close()


@pytest.mark.parametrize("delay,complete", [(1, True), (15, False)])
def test_reconnect_requires_new_observations_and_preserves_positions(practice, delay, complete):
    _, r = practice
    for t in range(157,181):
        tick(r, t)
    tick(r, 180.25)
    for i in range(13):
        second = 180 + delay + i
        out = r.consume(dict(snap(second), session_id="replacement"), OPEN + timedelta(seconds=second))
        if not i:
            assert out["entry"] is None and len(r.quotes.mids) == 1
    assert r.reconnects == 1 and r.complete == complete
    assert bool(out["entry"]) == complete
    for t in (208,209):
        r.consume(dict(snap(t,bid=".97",ask=".971"),session_id="replacement"), OPEN + timedelta(seconds=t))
    first = r.accounts[0]
    assert first.scoreboard()["open"] == 1 and first.scoreboard()["trades"] == 0  # It waits, however good the price.
    first.settle(dict(MARKET, status="finalized", result="yes"), OPEN + timedelta(seconds=901))
    assert first.scoreboard()["wins"] == 1


def test_one_ledger_error_cannot_suppress_price_or_other_accounts(practice, monkeypatch):
    _, r = practice

    def locked(*args):
        raise sqlite3.OperationalError("synthetic lock")

    monkeypatch.setattr(r.accounts[0], "on_quote", locked)
    for t in range(457,481):
        q = tick(r,t)
    assert r.accounts[0].state == "error" and r.gaps == 0 and q["entry"]
    assert r.accounts[-1].state == "buying"


def test_entry_features_timing_latency_and_persistence(practice):
    store, r = practice
    history = []
    for t in range(158,181):
        quote = tick(r,t)
        history.append((utc_iso(OPEN + timedelta(seconds=t)), r.book.immutable_copy()))
    expected = _evaluate_spec_entry(ORIGINAL, build_causal_window_ticks(MARKET, history)[-1])
    assert expected and quote["entry"] == {"side": expected[0], "limit": str(expected[1])}
    assert [len(a.broker.orders) for a in r.accounts] == [1,0]
    tick(r,180.249)
    first = r.accounts[0]
    assert first.broker.cash_balance_usd == 2000
    tick(r,180.25)
    assert first.broker.cash_balance_usd == D(2000) - net_buy_cost(".92", 100)
    same = Account(RECIPES[0], store, OPEN + timedelta(minutes=4))
    assert same.start == OPEN and same.broker.cash_balance_usd == first.broker.cash_balance_usd
    r.accounts[0] = same
    tick(r,182,bid=".969",ask=".970")
    tick(r,183,bid=".969",ask=".970")
    assert same.scoreboard()["trades"] == 0 and same.scoreboard()["open"] == 1
    for t in range(470,495):
        tick(r,t)
    # One buy per game, and a side that cost 96 cents before is left alone.
    assert [len(a.broker.episodes) for a in r.accounts] == [1,0]


def test_hold_pair_partial_and_official_outcome(practice):
    store, r = practice
    for t in range(469,481):
        tick(r,t)
    assert [a.scoreboard()["attempts"] for a in r.accounts] == [1,1]
    tick(r,481,size="12.50")
    tick(r,482,size="12.50")
    tick(r,485,bid=".6",ask=".61")
    tick(r,486,bid=".6",ask=".61")
    assert [a.scoreboard()["losses"] for a in r.accounts] == [0,0]
    t = OPEN + timedelta(seconds=901)
    for a in r.accounts:
        a.settle(dict(MARKET,status="closed",result="yes"),t)
    assert [a.scoreboard()["open"] for a in r.accounts] == [1,1]
    for a in r.accounts:
        for _ in range(2):
            a.settle(dict(MARKET,status="finalized",result="yes"),t)
        s = a.scoreboard()
        assert s["trades"] == 1 and s["open"] == 0
        assert D(s["recent"][0]["size"]) == D("12.5")
        assert D(s["net"]) + D(s["start"]) == D(s["cash"])
    assert [a.scoreboard()["wins"] for a in r.accounts] == [1,1]


def test_unfilled_restart_and_no_replay(practice):
    store, r = practice
    for t in range(469,481):
        tick(r,t)
    tick(r,485)
    for a in r.accounts:
        assert a.scoreboard()["unfilled"] == 1
        assert a.broker.available_cash_usd == a.recipe.start
    r = Round(MARKET, [Account(a.recipe,store,OPEN+timedelta(minutes=9)) for a in r.accounts])
    for t in range(550,585):
        tick(r,t)
    assert all(a.scoreboard()["attempts"] == 1 for a in r.accounts)


def test_restart_mid_round_keeps_positions_but_prevents_new_signals(practice):
    store, r = practice
    for t in range(160, 182):
        tick(r, t)
    restart = OPEN + timedelta(minutes=6)
    r = Round(MARKET, [Account(a.recipe, store, restart) for a in r.accounts], started_at=restart)
    for t in range(463, 484):
        assert tick(r, t)["entry"] is None
    assert [a.scoreboard()["attempts"] for a in r.accounts] == [1,0]
    assert [a.scoreboard()["open"] for a in r.accounts] == [1,0]


def test_no_overdraw_after_loss(practice):
    _, r = practice
    r.accounts[0].broker.cash_balance_usd = D(150)
    for t in range(460,483):
        tick(r,t)
    for a in r.accounts:
        a.settle(dict(MARKET,status="finalized",result="no"),OPEN+timedelta(seconds=901))
        assert a.scoreboard()["losses"] == 1
    market = dict(MARKET,ticker="KXBTC15M-26DEC182130-30",open_time=MARKET["close_time"],
                  close_time=utc_iso(OPEN+timedelta(minutes=30)))
    later = Round(market,r.accounts)
    for t in range(1360,1383):
        record = snap(t)
        record["ws_message"]["msg"]["market_ticker"] = market["ticker"]
        later.consume(record,OPEN+timedelta(seconds=t))
    assert later.accounts[0].state == "low_cash" and later.accounts[0].skipped_cash
    assert [a.scoreboard()["attempts"] for a in later.accounts] == [1,2]


def test_stale_disconnected_or_missing_fees_cannot_trade(practice):
    _, r = practice
    for t in range(450,481):
        rec = snap(t)
        r.consume(rec, OPEN + timedelta(seconds=t+4))
        rec["eval_fee_confirmed"] = False
        r.consume(rec, OPEN + timedelta(seconds=t))
    assert not any(a.broker.orders for a in r.accounts)
    tick(r,482)
    rec = snap(483)
    rec["ws_message"].update(type="orderbook_delta",seq=482002)
    r.consume(rec, OPEN+timedelta(seconds=483))
    assert not r.connection and r.gaps == 1 and not r.quotes.mids
    assert not any(a.broker.orders for a in r.accounts)


def test_dashboard_does_not_expose_orders_or_write_source(tmp_path):
    cfg = LabConfig(data_dir=tmp_path, research_dir=None,auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        api = create_app(config=cfg,store=store,parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        assert api.get("/api/practice").json["accounts"] == []
        folder = tmp_path/"quiet"
        folder.mkdir()
        publish(folder/"results.json",dict(mode="practice",accounts=[{"name":"Practice"}]))
        assert api.get("/api/practice").json["accounts"][0]["name"] == "Practice"
        assert api.post("/api/practice").status_code == 405
        assert api.post("/api/start").status_code == 404
        assert b'Practice recipes' in api.get("/").data
        with open_reader(tmp_path) as db:
            with pytest.raises(sqlite3.OperationalError):
                db.execute("DELETE FROM markets")
            assert current_market(db,OPEN) is None
            settle_open(db,[],OPEN)
        db.close()
    finally:
        store.close()
