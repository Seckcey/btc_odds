"""Synthetic prices only. The first accounts, their storage and the live app are not used."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, net_buy_cost
from kalshi_btc_lab.practice_health import PracticeHealth
from kalshi_btc_lab.quiet import RECIPES
from kalshi_btc_lab.quiet_trial_worker import TrialRound
from kalshi_btc_lab.quiet_trials import NO_LOSS_LIMIT, TRIALS, ImmediateTrial, TrialAccount
from kalshi_btc_lab.quiet_worker import rotate_accounts, settle_open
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


def order(r):
    """The signal comes at 180 seconds, the checked accounts order at 181.25, and their orders arrive at 181.5."""
    warm(r)
    send(r, 181.25)


def unknown(account, action="buy"):
    """Orders whose arrival nobody saw."""
    return sum(o.state == "cancelled_unobserved" and o.side_action == action for o in account.broker.orders.values())


@pytest.fixture
def batch(tmp_path):
    store = OperationalStore(tmp_path / "test.sqlite3")
    try:
        accounts = {t.key: TrialAccount(t, store, OPEN) for t in TRIALS}
        yield store, accounts, TrialRound(MARKET, list(accounts.values()), started_at=OPEN)
    finally:
        store.close()


def test_kept_accounts_continue_under_the_same_identity():
    # A new identity would start an account over with new money. Their settings must never change by accident.
    assert [r.experiment_id for r in RECIPES + TRIALS] == [
        "quiet_hold_32e3fc936dc912f0",
        "quiet_later_hold_3577dda5acc3a755",
        "trial_settle_19e521f5babcd6f5",
        "trial_no_stop_68b9e553cd5197cb",
    ]


def test_name_is_display_only_and_every_setting_counts():
    settle, goal = TRIALS
    assert goal.entry == NO_LOSS_LIMIT and goal.start == 2000 and goal.latency_ms == 250
    assert replace(goal, name="Display only").digest == goal.digest
    assert replace(goal, latency_ms=1500).digest != goal.digest
    assert replace(goal, entry=replace(NO_LOSS_LIMIT, target_roi=None)).digest != goal.digest
    assert replace(settle, hold=False).digest != settle.digest


@pytest.fixture
def execution(tmp_path):
    """The goal recipe with a plain order, and the way the Fair test and recipe tests run it."""
    store = OperationalStore(tmp_path / "execution.sqlite3")
    trials = (replace(TRIALS[1], key="plain"), ImmediateTrial("check", "Checked", NO_LOSS_LIMIT),
              *(ImmediateTrial(f"size_{n}", f"Checked, {n}", replace(NO_LOSS_LIMIT, contracts=D(n)), start=D(100))
                for n in (5, 10, 25, 100)))
    try:
        accounts = {t.key: TrialAccount(t, store, OPEN) for t in trials}
        yield accounts, TrialRound(MARKET, list(accounts.values()), started_at=OPEN)
    finally:
        store.close()


def test_immediate_missing_price_never_fills_on_a_later_book(execution):
    a, r = execution
    order(r)
    send(r, 181.5, ask=".925")
    send(r, 181.9)
    assert a["check"].scoreboard()["unfilled"] == 1
    assert a["check"].broker.available_cash_usd == D(2000)
    assert a["plain"].scoreboard()["open"] == 1
    send(r, 183)
    send(r, 184.25)
    assert a["check"].scoreboard()["attempts"] == 1


def test_immediate_partial_and_sale_floor(execution):
    a, r = execution
    order(r)
    send(r, 181.5, size="30")
    checked = a["check"]
    assert next(iter(checked.broker.episodes.values())).total_bought_qty == 30
    for n in (5, 10, 25):
        assert D(a[f"size_{n}"].scoreboard()["at_risk"]) == net_buy_cost(".92", n)
    send(r, 182, bid=".97", ask=".971")
    send(r, 182.25, bid=".89", ask=".90")
    sell = [o for o in checked.broker.orders.values() if o.side_action == "sell"][0]
    assert sell.time_in_force == "ioc" and sell.limit_price == D(".97")
    assert sell.filled_qty == 0 and not sell.is_active
    assert checked.scoreboard()["open"] == 1


def test_quality_and_cash_skips_persist_once_per_round(tmp_path, execution):
    a, r = execution
    health = PracticeHealth(tmp_path)
    a["size_100"].broker.cash_balance_usd = D(50)
    order(r)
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
        assert health.counts[a["size_100"].id] == 1
        assert [row["cash_skips"] for row in health.annotate([a["size_100"], a["check"]], [{}, {}])] == [1, 0]
    finally:
        health.close()


def test_immediate_recheck_skip_recovery_and_timed_exit(execution):
    a, r = execution
    checked = a["check"]
    warm(r)
    send(r, 181.25, size="20")
    assert checked.missed_check and not checked.broker.orders
    send(r, 182)
    send(r, 183.25)
    send(r, 183.50)
    assert not checked.missed_check
    assert checked.scoreboard()["open"] == 1
    send(r, 483.25)
    assert len(checked.broker.orders) == 2
    send(r, 483.50)
    assert checked.scoreboard()["recent"][0]["reason"] == "time_deadline"
    assert checked.scoreboard()["open"] == 0


def test_immediate_does_not_fill_after_gap_or_hold_reserved_cash(execution):
    a, r = execution
    order(r)
    checked = a["check"]
    assert checked.broker.reserved_cash_usd > 0
    r.gap()
    send(r, 183.25)
    assert unknown(checked) == 1
    assert checked.scoreboard()["unfilled"] == 0
    assert checked.broker.reserved_cash_usd == 0
    assert a["plain"].broker.cash_balance_usd < D(2000)


def test_silent_book_and_restart(execution):
    a, r = execution
    warm(r)
    checked = a["check"]
    # A long silence starts the check over. It does not count as a price that changed.
    send(r, 183)
    assert not checked.missed_check and not checked.broker.orders
    send(r, 184.25)
    r.caught_up(OPEN + timedelta(seconds=185.999))
    assert checked.broker.reserved_cash_usd > 0
    r.caught_up(OPEN + timedelta(seconds=186))
    assert checked.scoreboard()["open"] == 1
    assert D(checked.scoreboard()["at_risk"]) == net_buy_cost(".92", 100)
    assert checked.broker.reserved_cash_usd == 0


def test_restart_while_an_order_is_on_its_way(execution):
    a, r = execution
    order(r)
    checked = a["check"]
    assert checked.broker.has_active_orders
    for _ in range(2):
        checked = TrialAccount(checked.recipe, checked.broker.store, OPEN + timedelta(seconds=182))
        assert checked.start == OPEN
        assert checked.broker.available_cash_usd == 2000
        assert unknown(checked) == 1
        assert not checked.broker.has_active_orders


@pytest.mark.parametrize("boundary", [True, False])
def test_no_lookahead_when_price_returns_after_arrival(execution, boundary):
    a, r = execution
    order(r)
    change = snapshot(181.35, ask=".925")
    change["batch_eval_boundary"] = boundary
    r.consume(change, OPEN + timedelta(seconds=182))
    r.consume(snapshot(181.85), OPEN + timedelta(seconds=182))
    checked = a["check"]
    assert checked.scoreboard()["unfilled"] == 1
    assert checked.broker.available_cash_usd == 2000
    assert unknown(checked) == 0


def test_partial_profit_rechecks_remaining_sale(execution):
    a, r = execution
    order(r)
    checked = a["check"]
    send(r, 181.5)
    send(r, 182.25, bid=".97", ask=".971")
    partial = snapshot(182.5, bid=".97", ask=".971")
    partial["ws_message"]["msg"]["yes_dollars_fp"][0][1] = "10"
    r.consume(partial, OPEN + timedelta(seconds=182.5))
    assert next(iter(checked.broker.episodes.values())).open_quantity == 90
    # Below the goal it keeps the rest, however deep the price falls.
    for second, bid in ((183.25, ".88"), (183.5, ".60"), (183.75, ".60")):
        send(r, second, bid=bid, ask=D(bid) + D(".01"))
    assert len(checked.broker.orders) == 2 and checked.scoreboard()["open"] == 1
    for second in (184.25, 184.5):
        send(r, second, bid=".97", ask=".971")
    assert checked.scoreboard()["wins"] == 1


def test_pre_submission_frame_cannot_reprice_an_order(execution):
    a, r = execution
    order(r)
    change = dict(snapshot(181.15, ask=".925"), batch_eval_boundary=False)
    r.consume(change, OPEN + timedelta(seconds=181.35))
    send(r, 181.75)
    assert r.gaps == 1
    assert unknown(a["check"]) == 1


def test_sustained_backlog_on_same_connection_breaks_continuity(execution):
    a, r = execution
    for t in range(156, 180):
        send(r, t)
    for t in range(180, 194):
        r.consume(snapshot(t), OPEN + timedelta(seconds=195.9))
    assert r.last is None
    send(r, 196)
    assert not r.complete and not a["check"].broker.orders and len(r.quotes.mids) == 1


def test_restart_reconstructs_book_without_counting_or_trading_old_ticks(execution):
    a, r = execution
    order(r)
    send(r, 181.5)
    send(r, 300, bid=".97", ask=".971")
    prior = a["check"]
    restarted = OPEN + timedelta(seconds=300.5)
    checked = TrialAccount(prior.recipe, prior.broker.store, restarted)
    current = TrialRound(MARKET, [checked], started_at=restarted)
    current.consume(snapshot(179), restarted)
    current.consume(dict(snapshot(180), sid_seq_rejected=True), restarted)
    for t in (300, 300.25):
        current.consume(dict(snapshot(t, bid=".97", ask=".971"), session_id="before"), restarted)
    assert current.samples == current.reconnects == current.gaps == current.delayed == 0
    assert current.book.is_usable and current.fee == 1
    assert checked.scoreboard()["trades"] == 0 and unknown(checked, "sell") == 1
    assert not checked.broker.has_active_orders
    for t in (301, 301.25):
        send(current, t, bid=".97", ask=".971")
    assert current.samples == 2 and checked.scoreboard()["wins"] == 1


@pytest.mark.parametrize("case", ["late", "temporary_cross", "later_cross", "missing_stamp"])
def test_arrival_uses_only_conditions_at_due_instant(execution, case):
    a, r = execution
    order(r)
    if case == "late":
        r.consume(snapshot(181.65), OPEN + timedelta(seconds=183.21))
    elif case == "later_cross":
        send(r, 181.65, bid=".95")
    else:
        frame = dict(snapshot(181.35, bid=".95"), batch_eval_boundary=False)
        if case == "missing_stamp":
            del frame["ws_message"]["sending_ts_ms"]
        r.consume(frame, OPEN + timedelta(seconds=181.35))
        if case == "temporary_cross":
            send(r, 181.4)
        send(r, 181.65)
    checked = a["check"]
    assert unknown(checked) == int(case == "missing_stamp")
    assert (D(checked.scoreboard()["at_risk"]) > 0) == (case != "missing_stamp")


@pytest.mark.parametrize("post_close", [False, True])
def test_last_second_sale_drains_before_rotation(tmp_path, execution, monkeypatch, post_close):
    from kalshi_btc_lab.quiet_worker import Tape
    a, r = execution
    order(r)
    send(r, 181.5)
    send(r, 899)
    folder = tmp_path / f"date={OPEN.date()}" / f"market={MARKET['ticker']}"
    folder.mkdir(parents=True)
    path = folder / "orderbook_ws.jsonl"
    path.touch()
    if post_close:
        end = dict(snapshot(900.01), ticker_active=False, eval_fee_confirmed=False)
        path.write_text(json.dumps(end) + "\n")
    clock = [OPEN + timedelta(seconds=900.05)]
    monkeypatch.setattr("kalshi_btc_lab.quiet_worker.utc_now", lambda: clock[0])
    tape = Tape()
    try:
        assert not r.ready_to_rotate(tape, tmp_path, tmp_path / "gap.json", clock[0])
        assert a["check"].broker.has_active_orders
        clock[0] = OPEN + timedelta(seconds=900.8)
        assert r.ready_to_rotate(tape, tmp_path, tmp_path / "gap.json", clock[0])
        assert a["check"].scoreboard()["trades"] == 1
        assert unknown(a["check"], "sell") == 0
    finally:
        tape.close()


def test_rejected_preopen_frame_cannot_disqualify_the_upcoming_round(execution):
    a, r = execution
    r.consume(dict(snapshot(-.25), ticker_active=False), OPEN)
    send(r, 6)
    order(r)
    assert r.gaps == 0 and r.complete
    assert a["check"].scoreboard()["attempts"] == 1


def test_historical_damage_does_not_count_as_new_gaps_on_restart(tmp_path, monkeypatch):
    from kalshi_btc_lab.quiet_worker import Tape
    folder = tmp_path / f"date={OPEN.date()}" / f"market={MARKET['ticker']}"
    folder.mkdir(parents=True)
    path = folder / "orderbook_ws.jsonl"
    restart = OPEN + timedelta(seconds=300)
    monkeypatch.setattr("kalshi_btc_lab.quiet_worker.utc_now", lambda: restart + timedelta(seconds=1))
    path.write_text("bad line\n" + json.dumps(snapshot(210)) + "\n{}\n" +
                    json.dumps(snapshot(209)) + "\n" + json.dumps(snapshot(300.25)) + "\n")
    current = TrialRound(MARKET, [], started_at=restart)
    tape = Tape()
    try:
        tape.drain(current, tmp_path, tmp_path / "gap.json")
        assert current.samples == 1 and current.gaps == 0
        with path.open("a") as out:
            out.write("bad line\n")
        tape.drain(current, tmp_path, tmp_path / "gap.json")
        assert current.gaps == 1 and current.last is None
    finally:
        tape.close()


def test_ledger_failure_during_gap_cannot_take_down_other_accounts(execution, monkeypatch):
    a, r = execution
    order(r)

    def locked(*args):
        raise sqlite3.OperationalError("synthetic lock")

    monkeypatch.setattr(a["check"], "interrupt", locked)
    r.gap()
    r.gap()
    send(r, 181.75)
    assert a["check"].state == "error"
    assert a["plain"].broker.cash_balance_usd < 2000


def test_delayed_high_bid_rules_out_entry_but_does_not_count_as_fresh(execution):
    a, r = execution
    send(r, 155)
    r.consume(snapshot(156, bid=".97", ask=".971"), OPEN + timedelta(seconds=157.75))
    assert r.quotes.peaks["yes"] == .97 and r.delayed == 1 and not r.quotes.mids
    for t in range(158, 183):
        send(r, t)
    assert r.complete and r.samples == 26
    assert not any(account.broker.orders for account in a.values())


def test_rollover_and_settlement_errors_are_local_to_affected_account(execution, monkeypatch):
    a, r = execution
    order(r)
    send(r, 181.5)
    now = OPEN + timedelta(seconds=902)
    plain, checked, other = a["plain"], a["check"], a["size_5"]
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
    db.execute("INSERT INTO markets VALUES(?,?,?,?,?)",
               (MARKET["ticker"], "finalized", MARKET["close_time"], MARKET["close_time"], "yes"))

    def locked(*args):
        raise sqlite3.OperationalError("synthetic")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(plain.broker, "expire_stale_orders", locked)
            patch.setattr(checked, "settle", locked)
            rotate_accounts(r.accounts, now, r)
            settle_open(db, r.accounts, now, r)
            assert r.failed == {id(plain), id(checked)}
            assert plain.state == checked.state == "error"
            assert checked.scoreboard()["open"] == plain.scoreboard()["open"] == 1
            assert other.scoreboard()["wins"] == 1
        recovered = TrialRound(MARKET, r.accounts, started_at=now)
        rotate_accounts(r.accounts, now, recovered)
        for _ in range(2):
            settle_open(db, r.accounts, now, recovered)
        assert all(acct.scoreboard()["wins"] == 1 for acct in r.accounts)
    finally:
        db.close()


def test_statistics_reopen_preserves_same_round_baseline(tmp_path, execution):
    _, r = execution
    health = PracticeHealth(tmp_path)
    warm(r)
    assert health.observe(r)["samples"] == 24
    lock = sqlite3.connect(health.path)
    try:
        lock.execute("BEGIN IMMEDIATE")
        send(r, 181)
        assert health.observe(r) == {"unavailable": True}
        lock.rollback()
        health.retry_after = 0
        send(r, 182)
        assert health.observe(r)["samples"] == 26
        assert health.observe(r)["samples"] == 26
    finally:
        lock.close()
        health.close()


def test_statistics_failure_cannot_block_prices(tmp_path, execution):
    a, r = execution
    (tmp_path / "observations.sqlite3").mkdir()
    health = PracticeHealth(tmp_path)
    assert health.observe(r) == {"unavailable": True}
    order(r)
    send(r, 181.5)
    assert a["check"].scoreboard()["open"] == 1
    assert health.annotate([a["check"]], [{}])[0]["cash_skips"] is None
    health.close()


def test_goal_sells_at_its_fee_adjusted_price_and_settle_waits(batch):
    _, a, r = batch
    warm(r)
    send(r, 180.25)
    send(r, 181.5)
    goal = a["no_stop"]
    assert goal.broker.cash_balance_usd == D(2000) - net_buy_cost(".92", 100)
    bid = minimum_exit_grid_bid(net_buy_cost(".92", 100), 100, target_roi=D(".03"))
    send(r, 185, bid=bid - D(".001"), ask=bid)
    assert len(goal.broker.orders) == 1
    for second in (185.25, 185.5):
        send(r, second, bid=bid, ask=bid + D(".001"))
    stats = goal.scoreboard()
    assert stats["trades"] == 1 and stats["recent"][0]["reason"] == "target_3pct"
    assert D(stats["net"]) >= net_buy_cost(".92", 100) * D(".03")
    assert a["settle"].scoreboard()["open"] == 1


def test_unreachable_goal_keeps_its_cash_and_never_lowers_the_target(batch):
    # A fee five times as high leaves no room for 3%.
    _, a, r = batch
    warm(r, bid=".957", ask=".958", multiplier="5")
    assert a["no_stop"].state == "no_room"
    assert a["no_stop"].broker.available_cash_usd == 2000 and not a["no_stop"].broker.orders
    assert a["settle"].state == "buying"


def test_a_falling_price_never_sells_but_the_clock_does(batch):
    _, a, r = batch
    warm(r)
    send(r, 181)
    for i, price in enumerate((".85", ".76", ".60", ".30")):
        for second in (182 + 2 * i, 183 + 2 * i):
            send(r, second, bid=price, ask=D(price) + D(".01"))
    assert a["no_stop"].scoreboard()["trades"] == 0 and len(a["no_stop"].broker.orders) == 1
    for t in (481, 482):
        send(r, t, bid=".30", ask=".31")
    assert a["no_stop"].scoreboard()["recent"][0]["reason"] == "time_deadline"
    assert a["no_stop"].scoreboard()["losses"] == 1
    assert a["settle"].scoreboard()["open"] == 1


def test_clocks_and_settlement_survive_restart(batch):
    store, a, r = batch
    warm(r)
    send(r, 181)
    restarted = OPEN + timedelta(seconds=219)
    b = {t.key: TrialAccount(t, store, restarted) for t in TRIALS}
    r = TrialRound(MARKET, list(b.values()), started_at=restarted)
    goal, settle = b["no_stop"], b["settle"]
    send(r, 479.75)
    assert len(goal.broker.orders) == 1
    send(r, 480)
    send(r, 480.25)
    stats = goal.scoreboard()
    assert stats["trades"] == stats["attempts"] == 1 and stats["recent"][0]["reason"] == "time_deadline"
    assert settle.start == OPEN and settle.scoreboard()["open"] == 1
    for _ in range(2):
        settle.settle(dict(MARKET, status="finalized", result="yes"), OPEN + timedelta(seconds=902))
    stats = settle.scoreboard()
    assert stats["wins"] == stats["trades"] == 1
    assert D(stats["cash"]) == D(2100) - net_buy_cost(".92", 100)


def test_gap_and_restart_cannot_backfill(batch):
    _, a, r = batch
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


def test_smaller_orders_continue_after_a_loss_without_refilling(execution):
    a, r = execution
    order(r)
    send(r, 181.5)
    for n in (5, 10, 25, 100):
        account = a[f"size_{n}"]
        assert account.broker.cash_balance_usd == D(100) - net_buy_cost(".92", n)
    for second in (482, 482.25):
        send(r, second, bid=".60", ask=".61")
    balances = {n: a[f"size_{n}"].broker.cash_balance_usd for n in (5, 10, 25, 100)}
    assert 100 > balances[5] > balances[10] > balances[25] > balances[100]
    assert balances[100] < 70
    after = dict(MARKET, open_time=MARKET["close_time"], close_time=utc_iso(OPEN + timedelta(minutes=30)),
                 ticker="KXBTC15M-26DEC190030-30")
    later = TrialRound(after, list(a.values()), started_at=OPEN)
    for second in range(1060, 1084):
        record = snapshot(second)
        record["ws_message"]["msg"]["market_ticker"] = after["ticker"]
        later.consume(record, OPEN + timedelta(seconds=second))
    assert a["size_100"].state == "low_cash"
    assert a["size_100"].broker.cash_balance_usd == balances[100]
    assert a["size_100"].scoreboard()["attempts"] == 1
    for n in (5, 10, 25):
        assert a[f"size_{n}"].scoreboard()["attempts"] == 2
        assert a[f"size_{n}"].broker.cash_balance_usd == balances[n] - net_buy_cost(".92", n)
    assert a["check"].scoreboard()["attempts"] == 2


def test_results_are_read_only_and_separate_from_the_first_accounts(tmp_path):
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=False)
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    try:
        client = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        route = "/api/practice/comparisons"
        assert client.get(route).json["accounts"] == []
        folder = tmp_path / "comparisons"
        folder.mkdir()
        (folder / "results.json").write_text(json.dumps({"mode": "practice", "accounts": [{"key": "settle"}]}))
        assert client.get(route).json["accounts"] == [{"key": "settle"}]
        assert client.get("/api/practice").json["accounts"] == []
        assert client.post(route).status_code == 405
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
