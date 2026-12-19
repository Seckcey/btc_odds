"""Synthetic prices only. The original account, storage and live app are not used."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, net_buy_cost
from kalshi_btc_lab.quiet import ORIGINAL, RECIPES
from kalshi_btc_lab.quiet_trial_worker import TrialRound
from kalshi_btc_lab.quiet_trials import TRIALS, EXECUTION_TRIALS, TrialAccount, comparison
from kalshi_btc_lab.practice_health import PracticeHealth
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso
from kalshi_btc_lab.web import create_app

OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
MARKET = {
    "ticker": "KXBTC15M-26DEC190015-15", "open_time": utc_iso(OPEN),
    "close_time": utc_iso(OPEN + timedelta(minutes=15)), "price_ranges": DEFAULT_TAPERED_PRICE_RANGES,
}


def snapshot(second, bid=".919", ask=".920", size="500", multiplier="1"):
    ts = OPEN + timedelta(seconds=second)
    return dict(session_id="test", received_at_utc=utc_iso(ts), batch_eval_boundary=True,
                l2_clear_gen=1, ticker_active=True, eval_fee_confirmed=True, eval_fee_multiplier=multiplier,
                ws_message=dict(type="orderbook_snapshot", sid=1, seq=round(second * 1000),
                                sending_ts_ms=int(ts.timestamp() * 1000),
                                msg=dict(market_ticker=MARKET["ticker"], yes_dollars_fp=[[str(bid), "500"]],
                                         no_dollars_fp=[[str(1 - D(ask)), size]])))


def send(r, second, **opts):
    assert r.consume(snapshot(second, **opts), OPEN + timedelta(seconds=second)) is None


def warm(r, **opts):
    for second in range(157, 181):
        send(r, second, **opts)


@pytest.fixture
def batch(tmp_path):
    store = OperationalStore(tmp_path / "test.sqlite3")
    try:
        accounts = {t.key: TrialAccount(t, store, OPEN) for t in TRIALS}
        yield store, accounts, TrialRound(MARKET, list(accounts.values()), started_at=OPEN)
    finally:
        store.close()


def test_distinct_ledgers_and_frozen_comparison():
    assert len({t.experiment_id for t in TRIALS}) == len({t.key for t in TRIALS}) == len(TRIALS) == 25
    assert not {r.experiment_id for r in RECIPES}.intersection(t.experiment_id for t in TRIALS)
    original = next(t for t in TRIALS if t.key == "goal_3")
    assert original.entry == ORIGINAL and original.start == 2000 and original.latency_ms == 250
    assert replace(original, name="Display only").digest == original.digest
    assert replace(original, latency_ms=1500).digest != original.digest
    assert replace(original, entry=replace(ORIGINAL, target_roi=None)).digest != original.digest
    assert net_buy_cost(".905", 100) * D("1.10") > 100
    assert minimum_exit_grid_bid(net_buy_cost(".89", 100), 100, target_roi=".10") is not None
    assert len({t.experiment_id for t in (*TRIALS, *EXECUTION_TRIALS)}) == 32


@pytest.fixture
def execution(tmp_path):
    store = OperationalStore(tmp_path / "execution.sqlite3")
    try:
        accounts = {t.key: TrialAccount(t, store, OPEN) for t in EXECUTION_TRIALS}
        yield accounts, TrialRound(MARKET, list(accounts.values()), started_at=OPEN)
    finally:
        store.close()


def test_immediate_missing_price_never_fills_on_a_later_book(execution):
    a, r = execution
    warm(r)
    send(r, 180.25, ask=".925")
    send(r, 180.6)
    assert a["exec_fast"].scoreboard()["unfilled"] == 1
    assert a["exec_fast"].broker.available_cash_usd == D("2000")
    assert a["exec_reference"].scoreboard()["open"] == 1
    send(r, 181.25, ask=".925")
    assert a["exec_check"].scoreboard()["attempts"] == 0
    send(r, 182, bid=".97", ask=".971")
    send(r, 182.25, bid=".97", ask=".971")
    summary = {x["key"]:x for x in comparison(list(a.values()))}
    assert summary["exec_fast"]["paired"] == summary["exec_fast"]["paired_misses"] == 1
    assert D(summary["exec_fast"]["paired_net"]) == 0
    assert D(summary["exec_fast"]["control_net"]) > 0
    assert summary["exec_fast"]["matched"] == 0


def test_immediate_partial_and_sale_floor(execution):
    a, r = execution
    warm(r)
    send(r, 180.25, size="30")
    send(r, 180.75)
    fast = a["exec_fast"]
    assert next(iter(fast.broker.episodes.values())).total_bought_qty == 30
    send(r, 181.25)
    send(r, 181.50)
    for n in (5,10,25,100):
        acc = a[f"exec_{n}"]
        assert acc.scoreboard()["open"] == 1
        assert D(acc.scoreboard()["at_risk"]) == net_buy_cost(".92", n)
    send(r, 182, bid=".97", ask=".971")
    send(r, 182.25, bid=".89", ask=".90")
    sell = [o for o in fast.broker.orders.values() if o.side_action == "sell"][0]
    assert sell.time_in_force == "ioc" and sell.limit_price == D(".97")
    assert sell.filled_qty == 0 and not sell.is_active
    assert fast.scoreboard()["open"] == 1


def test_quality_and_cash_skips_persist_once_per_round(tmp_path, execution):
    a, r = execution
    health = PracticeHealth(tmp_path)
    a["exec_100"].broker.cash_balance_usd = D(50)
    warm(r)
    send(r, 181.25)
    r.consume(snapshot(182), OPEN + timedelta(seconds=186))
    changed = snapshot(193)
    changed["session_id"] = "reconnected"
    r.consume(changed, OPEN + timedelta(seconds=193))
    stats = health.observe(r)
    assert stats["delayed"] == 1 and stats["reconnects"] == 1 and stats["longest_pause"] > 10
    assert stats["affected"] == 1
    assert health.observe(r) == stats
    health.close()
    health = PracticeHealth(tmp_path)
    try:
        assert health.observe(TrialRound(MARKET, list(a.values()), started_at=OPEN))["samples"] == stats["samples"]
        assert health.counts[a["exec_100"].id] == 1
    finally:
        health.close()


def test_immediate_recheck_skip_recovery_and_timed_exit(execution, tmp_path):
    a, r = execution
    health = PracticeHealth(tmp_path)
    checked = a["exec_check"]
    try:
        warm(r)
        send(r, 181.25, size="20")
        health.observe(r)
        assert health.changed[checked.id] == 1 and not checked.broker.orders
        send(r, 182)
        send(r, 183.25)
        send(r, 183.50)
        health.observe(r)
        assert health.changed[checked.id] == 0
        assert checked.scoreboard()["open"] == 1
        send(r, 483.25)
        send(r, 484.49)
        assert len(checked.broker.orders) == 1
        send(r, 484.5)
        send(r, 484.75)
        assert checked.scoreboard()["recent"][0]["reason"] == "time_deadline"
        assert checked.scoreboard()["open"] == 0
    finally:
        health.close()


def test_immediate_does_not_fill_after_gap_or_hold_reserved_cash(execution):
    a, r = execution
    warm(r)
    fast = a["exec_fast"]
    assert fast.broker.reserved_cash_usd > 0
    send(r, 182)
    assert fast.scoreboard()["unfilled"] == 1
    assert fast.broker.reserved_cash_usd == 0
    assert a["exec_reference"].broker.cash_balance_usd < D(2000)


def test_statistics_failure_cannot_block_prices(tmp_path, execution):
    a, r = execution
    (tmp_path / "observations.sqlite3").mkdir()
    health = PracticeHealth(tmp_path)
    assert health.observe(r) == {"unavailable": True}
    warm(r)
    send(r, 180.25)
    assert a["exec_fast"].scoreboard()["open"] == 1
    assert health.annotate([a["exec_fast"]], [{}])[0]["cash_skips"] is None
    health.close()


def test_all_goals_sell_at_their_own_fee_adjusted_price(batch):
    _, a, r = batch
    warm(r)
    send(r, 180.25)
    send(r, 181.5)
    assert a["goal_3"].broker.cash_balance_usd == D(2000) - net_buy_cost(".92", 100)
    for i, n in enumerate((1, 2, 3, 4, 5, 7)):
        bid = minimum_exit_grid_bid(net_buy_cost(".92", 100), 100, target_roi=D(n)/100)
        t = 185 + i * 2
        send(r, t, bid=bid - D(".001"), ask=bid)
        account = a[f"goal_{n}"]
        assert len(account.broker.orders) == 1
        send(r, t + .25, bid=bid, ask=bid + D(".001"))
        send(r, t + .5, bid=bid, ask=bid + D(".001"))
        stats = account.scoreboard()
        assert stats["trades"] == 1 and stats["recent"][0]["reason"] == f"target_{n}pct"
        assert D(stats["net"]) >= net_buy_cost(".92", 100) * D(n) / 100
    assert a["timer_5"].scoreboard()["open"] == a["settle"].scoreboard()["open"] == 1
    results = {s["key"]: s for s in comparison(list(a.values()))}
    assert results["goal_7"]["hits"] == results["goal_7"]["matched"] == 1
    assert D(results["goal_7"]["difference"]) == D(results["goal_7"]["net"]) - D(results["goal_3"]["net"])
    assert results["settle"]["hits"] is None and results["settle"]["difference"] is None


def test_unreachable_goals_keep_cash_and_never_lower_the_target(batch):
    _, a, r = batch
    warm(r, bid=".957", ask=".958")
    assert a["goal_3"].state == "buying"
    assert a["goal_5"].state == a["goal_7"].state == "no_room"
    assert a["goal_7"].broker.available_cash_usd == 2000
    assert not a["goal_7"].broker.orders
    assert all(not x.broker.orders for k, x in a.items() if k.startswith("lower_"))


def test_no_silent_three_percent_floor_when_fee_changes(batch):
    _, a, r = batch
    warm(r, bid=".957", ask=".958", multiplier="5")
    assert a["goal_3"].state == "no_room"
    assert a["goal_1"].state == a["timer_5"].state == "buying"


def test_lower_price_control_and_ten_percent(batch):
    _, a, r = batch
    warm(r, bid=".87", ask=".88")
    send(r, 180.25, bid=".87", ask=".88")
    assert {k for k, x in a.items() if x.broker.episodes} == {"lower_3", "lower_7", "lower_10", "lower_settle"}
    for second in (182, 183):
        send(r, second, bid=".96", ask=".961")
    assert a["lower_3"].scoreboard()["trades"] == a["lower_7"].scoreboard()["trades"] == 1
    assert not a["lower_10"].scoreboard()["trades"]
    for second in (184, 185):
        send(r, second, bid=".99", ask=".991")
    rows = {s["key"]: s for s in comparison(list(a.values()))}
    assert rows["lower_10"]["hits"] == rows["lower_10"]["matched"] == 1
    assert rows["lower_10"]["reference"] == "lower_3" and rows["lower_settle"]["open"] == 1


def test_losses_timers_and_waiting_have_distinct_exits(batch):
    _, a, r = batch
    warm(r)
    send(r, 181)
    # After both fees these are losses of 9.09%, 14.74%, 19.23% and 25.93%.
    for i, price in enumerate((".85", ".80", ".76", ".70")):
        for second in (182 + 2*i, 183 + 2*i):
            send(r, second, bid=price, ask=D(price) + D(".01"))
        assert a[("stop_5", "stop_10", "stop_15", "goal_3")[i]].scoreboard()["losses"] == 1
        assert a[("stop_10", "stop_15", "goal_3", "no_stop")[i]].scoreboard()["trades"] == 0
    assert a["settle"].scoreboard()["open"] == 1
    assert a["stop_only"].scoreboard()["recent"][0]["reason"] == "loss_stop"
    for t in (481, 482):
        send(r, t)
    assert a["no_stop"].scoreboard()["recent"][0]["reason"] == "time_deadline"


def test_clocks_and_settlement_survive_restart(batch):
    store, a, r = batch
    warm(r)
    send(r, 181)
    restarted = OPEN + timedelta(seconds=219)
    b = {t.key: TrialAccount(t, store, restarted) for t in TRIALS}
    r = TrialRound(MARKET, list(b.values()), started_at=restarted)
    for n in (1, 3, 5):
        t = 180 + 60 * n
        send(r, t - .25)
        assert len(b[f"timer_{n}"].broker.orders) == 1
        send(r, t)
        send(r, t + .25)
        stats = b[f"timer_{n}"].scoreboard()
        assert stats["trades"] == stats["attempts"] == 1 and stats["recent"][0]["reason"] == "time_deadline"
    for name in ("settle", "stop_only"):
        assert b[name].start == OPEN and b[name].scoreboard()["open"] == 1
        for _ in range(2):
            b[name].settle(dict(MARKET, status="finalized", result="yes"), OPEN + timedelta(seconds=902))
        stats = b[name].scoreboard()
        assert stats["wins"] == stats["trades"] == 1
        assert D(stats["cash"]) == D(2100) - net_buy_cost(".92", 100)
    assert not b["lower_3"].broker.orders


def test_latency_partial_quantity_and_no_false_match(batch):
    _, a, r = batch
    warm(r)
    send(r, 180.25, size="100")
    assert a["slow"].broker.cash_balance_usd == 2000
    assert a["half"].broker.cash_balance_usd == D(2000) - net_buy_cost(".92", 50)
    send(r, 185)
    assert a["slow"].scoreboard()["unfilled"] == 1
    for t in (186, 187):
        send(r, t, bid=".97", ask=".971")
    rows = {s["key"]: s for s in comparison(list(a.values()))}
    assert rows["half"]["trades"] == 1 and rows["half"]["matched"] == 0
    assert rows["half"]["difference"] is None and rows["goal_3"]["matched"] == 1


def test_gap_and_restart_cannot_backfill(batch):
    store, a, r = batch
    warmup = OPEN + timedelta(seconds=150)
    restarted = TrialRound(MARKET, list(a.values()), started_at=warmup)
    warm(restarted)
    for t in range(160, 190):
        r.consume(snapshot(t), OPEN + timedelta(seconds=t + 3))
    assert not any(x.broker.orders for x in a.values())
    send(r, 192)
    bad = snapshot(193)
    bad["ws_message"].update(type="orderbook_delta", seq=193500)
    r.consume(bad, OPEN + timedelta(seconds=193))
    assert r.gaps == 1 and not r.quotes.mids


def test_smaller_orders_continue_after_a_loss_without_refilling(batch):
    _, a, r = batch
    warm(r)
    send(r, 180.25)
    for n in (5, 10, 25, 100):
        account = a[f"size_{n}"]
        assert account.broker.cash_balance_usd == D(100) - net_buy_cost(".92", n)
        assert account.scoreboard()["quantity"] == n
    send(r, 182, bid=".60", ask=".61")
    send(r, 183, bid=".60", ask=".61")
    balances = {n: a[f"size_{n}"].broker.cash_balance_usd for n in (5, 10, 25, 100)}
    assert 100 > balances[5] > balances[10] > balances[25] > balances[100]
    assert balances[100] < 70
    after = dict(MARKET, open_time=MARKET["close_time"], close_time=utc_iso(OPEN + timedelta(minutes=30)),
                 ticker="KXBTC15M-26DEC190030-30")
    later = TrialRound(after, list(a.values()), started_at=OPEN)
    for second in range(1060, 1082):
        record = snapshot(second)
        record["ws_message"]["msg"]["market_ticker"] = after["ticker"]
        later.consume(record, OPEN + timedelta(seconds=second))
    assert a["size_100"].state == "low_cash"
    assert a["size_100"].broker.cash_balance_usd == balances[100]
    assert a["size_100"].scoreboard()["attempts"] == 1
    for n in (5, 10, 25):
        assert a[f"size_{n}"].scoreboard()["attempts"] == 2
        assert a[f"size_{n}"].broker.cash_balance_usd == balances[n] - net_buy_cost(".92", n)
    assert a["goal_3"].scoreboard()["attempts"] == 2


def test_comparison_is_read_only_and_separate_from_original(tmp_path):
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        client = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        route = "/api/practice/comparisons"
        assert client.get(route).json["accounts"] == []
        folder = tmp_path / "comparisons"
        folder.mkdir()
        (folder / "results.json").write_text(json.dumps({"mode": "practice", "accounts": [{"key": "timer_5"}]}))
        assert client.get(route).json["accounts"] == [{"key": "timer_5"}]
        assert client.get("/api/practice").json["accounts"] == []
        assert client.post(route).status_code == 405
        assert b"All 25 new tests" in client.get("/").data
    finally:
        store.close()


def test_dashboard_requires_sign_in_before_showing_comparisons(tmp_path):
    from kalshi_btc_lab.auth import hash_password
    import secrets

    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=True,
                    dashboard_username="tester", dashboard_password_hash=hash_password(secrets.token_hex(20)),
                    dashboard_session_secret=secrets.token_hex(32))
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        api = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        assert api.get("/api/practice/comparisons").status_code == 401
    finally:
        store.close()
