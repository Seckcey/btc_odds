"""Synthetic prices only. The original account, storage and live app are not used."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, minimum_exit_grid_bid, net_buy_cost
from kalshi_btc_lab.quiet import ORIGINAL, RECIPES
from kalshi_btc_lab.quiet_trial_worker import TrialRound
from kalshi_btc_lab.quiet_worker import rotate_accounts, settle_open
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


def test_preserve_thirty_accounts_and_isolate_new_execution_policy():
    # The combined dashboard uses these keys for the 37 recipe detail options.
    assert len({r.key for r in RECIPES + TRIALS + EXECUTION_TRIALS}) == 37
    current = [r.experiment_id for r in RECIPES + TRIALS + EXECUTION_TRIALS]
    assert current == [
        "quiet_original_777da86164bdaea6",
        "quiet_later_0f594294e63ef44b",
        "quiet_hold_32e3fc936dc912f0",
        "quiet_later_hold_3577dda5acc3a755",
        "quiet_hundred_0e1d51ecf9f87a33",
        "trial_goal_1_888349f00282e8a8",
        "trial_goal_2_1daa68bd2df5668e",
        "trial_goal_3_b5da603f877482c9",
        "trial_goal_4_d919371be5a9e7c9",
        "trial_goal_5_dbf46e1bde5d6202",
        "trial_goal_7_8bd3fa566af6f531",
        "trial_settle_19e521f5babcd6f5",
        "trial_timer_1_a511131fd81571e8",
        "trial_timer_3_0ea9fb9daef1c166",
        "trial_timer_5_5b1cae32618de595",
        "trial_stop_only_d0e49616ffedf287",
        "trial_stop_5_f285a1147b916ccb",
        "trial_stop_10_d496fffbed1dd615",
        "trial_stop_15_ad5d1987204162ff",
        "trial_no_stop_68b9e553cd5197cb",
        "trial_lower_3_ea0890e111c20ec5",
        "trial_lower_7_6c677d3c3b26dae3",
        "trial_lower_10_92179d8d9521f7fe",
        "trial_lower_settle_d63884ce25bbfc77",
        "trial_slow_ecc15aac862fa867",
        "trial_half_0c9d1a7887d0cffc",
        "trial_size_5_b48862525b198483",
        "trial_size_10_3528109b0e6f115b",
        "trial_size_25_816070afd34bc7a3",
        "trial_size_100_58012ac848e9326d",
        "trial_exec_reference_2ce99a11f3b188cf",
        "trial_exec_fast_3c1f6aa66f81dd03",
        "trial_exec_check_5752cb5b19ccd52c",
        "trial_exec_5_4eb3e7be59614fee",
        "trial_exec_10_328b485ef0da2b0a",
        "trial_exec_25_837b6cfe571808de",
        "trial_exec_100_94750712b259a803",
    ]
    retired = {
        "trial_exec_reference_781e469443eac708",
        "trial_exec_fast_ed0f85be3bb9d74f",
        "trial_exec_check_c909dc5361acd552",
        "trial_exec_5_9ee31dadaaef47c5",
        "trial_exec_10_68f7fdbb12b7acef",
        "trial_exec_25_98195d60ca4d049d",
        "trial_exec_100_58bb00ed3e15b729",
    }
    assert not retired.intersection(current)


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
        assert len(checked.broker.orders) == 2
        send(r, 483.50)
        assert checked.scoreboard()["recent"][0]["reason"] == "time_deadline"
        assert checked.scoreboard()["open"] == 0
    finally:
        health.close()


def test_immediate_does_not_fill_after_gap_or_hold_reserved_cash(execution):
    a, r = execution
    warm(r)
    fast = a["exec_fast"]
    assert fast.broker.reserved_cash_usd > 0
    r.gap()
    send(r, 182)
    assert fast.scoreboard()["unknown_buys"] == 1
    assert fast.scoreboard()["unfilled"] == 0
    assert fast.broker.reserved_cash_usd == 0
    assert a["exec_reference"].broker.cash_balance_usd < D(2000)


def test_silent_book_and_restart(execution):
    a, r = execution
    warm(r)
    fast = a["exec_fast"]
    r.caught_up(OPEN + timedelta(seconds=181.749))
    assert fast.broker.reserved_cash_usd > 0
    r.caught_up(OPEN + timedelta(seconds=182))
    assert fast.scoreboard()["open"] == 1
    assert D(fast.scoreboard()["at_risk"]) == net_buy_cost(".92", 100)
    assert fast.broker.reserved_cash_usd == 0
    send(r, 183)
    assert not a["exec_check"].missed_check
    send(r, 184.25)
    checked = a["exec_check"]
    assert checked.broker.has_active_orders
    for _ in range(2):
        checked = TrialAccount(checked.recipe, checked.broker.store, OPEN + timedelta(seconds=185))
        assert checked.start == OPEN
        assert checked.broker.available_cash_usd == 2000
        assert checked.scoreboard()["unknown_buys"] == 1
        assert not checked.broker.has_active_orders


@pytest.mark.parametrize("boundary", [True, False])
def test_no_lookahead_when_price_returns_after_arrival(execution, boundary):
    a, r = execution
    warm(r)
    change = snapshot(180.10, ask=".925")
    change["batch_eval_boundary"] = boundary
    r.consume(change, OPEN + timedelta(seconds=180.75))
    r.consume(snapshot(180.6), OPEN + timedelta(seconds=180.75))
    fast = a["exec_fast"]
    assert fast.scoreboard()["unfilled"] == 1
    assert fast.broker.available_cash_usd == 2000
    assert fast.scoreboard()["unknown_buys"] == 0


def test_partial_profit_rechecks_remaining_sale(execution):
    a, r = execution
    warm(r)
    fast = a["exec_fast"]
    send(r, 180.25)
    send(r, 181, bid=".97", ask=".971")
    partial = snapshot(181.25, bid=".97", ask=".971")
    partial["ws_message"]["msg"]["yes_dollars_fp"][0][1] = "10"
    r.consume(partial, OPEN + timedelta(seconds=181.25))
    assert next(iter(fast.broker.episodes.values())).open_quantity == 90
    send(r, 182, bid=".88", ask=".89")
    send(r, 182.25, bid=".88", ask=".89")
    assert len(fast.broker.orders) == 2 and fast.scoreboard()["open"] == 1
    for second in (183, 183.25):
        send(r, second, bid=".97", ask=".971")
    assert fast.scoreboard()["wins"] == 1


def test_unfilled_loss_order_after_profit_does_not_force_sale_on_recovery(execution):
    a, r = execution
    warm(r)
    fast = a["exec_fast"]
    send(r, 180.25)
    send(r, 181, bid=".97", ask=".971")
    partial = snapshot(181.25, bid=".97", ask=".971")
    partial["ws_message"]["msg"]["yes_dollars_fp"][0][1] = "10"
    r.consume(partial, OPEN + timedelta(seconds=181.25))
    send(r, 182, bid=".60", ask=".61")
    send(r, 182.10, bid=".50", ask=".51")
    send(r, 182.60, bid=".88", ask=".89")
    assert not fast.broker.has_active_orders
    assert next(iter(fast.broker.episodes.values())).open_quantity == 90


def test_pre_submission_frame_cannot_reprice_an_order(execution):
    a, r = execution
    warm(r)
    change = dict(snapshot(179.9,ask=".925"), batch_eval_boundary=False)
    r.consume(change, OPEN+timedelta(seconds=180.1))
    send(r,180.5)
    assert r.gaps == 1
    assert a["exec_fast"].scoreboard()["unknown_buys"] == 1


def test_sustained_backlog_on_same_connection_breaks_continuity(execution):
    a, r = execution
    for t in range(156,180):
        send(r,t)
    for t in range(180,194):
        r.consume(snapshot(t), OPEN + timedelta(seconds=195.9))
    assert r.last is None
    send(r,196)
    assert not r.complete and not a["exec_fast"].broker.orders and len(r.quotes.mids) == 1


def test_restart_reconstructs_book_without_counting_or_trading_old_ticks(execution):
    a, r = execution
    warm(r)
    send(r,180.25)
    send(r,300,bid=".97",ask=".971")
    prior = a["exec_fast"]
    restarted = OPEN + timedelta(seconds=300.5)
    fast = TrialAccount(prior.recipe,prior.broker.store,restarted)
    current = TrialRound(MARKET,[fast],started_at=restarted)
    current.consume(snapshot(179), restarted)
    current.consume(dict(snapshot(180),sid_seq_rejected=True), restarted)
    for t in (300,300.25):
        current.consume(dict(snapshot(t,bid=".97",ask=".971"),session_id="before"),restarted)
    assert current.samples == current.reconnects == current.gaps == current.delayed == 0
    assert current.book.is_usable and current.fee == 1
    assert fast.scoreboard()["trades"] == 0 and fast.scoreboard()["unknown_sales"] == 1
    assert not fast.broker.has_active_orders
    for t in (301,301.25):
        send(current,t,bid=".97",ask=".971")
    assert current.samples == 2 and fast.scoreboard()["wins"] == 1


@pytest.mark.parametrize("case", ["late", "temporary_cross", "later_cross", "missing_stamp"])
def test_arrival_uses_only_conditions_at_due_instant(execution, case):
    a,r = execution
    warm(r)
    if case == "late":
        r.consume(snapshot(180.4), OPEN+timedelta(seconds=181.96))
    elif case == "later_cross":
        send(r,180.4,bid=".95")
    else:
        frame = dict(snapshot(180.1,bid=".95"),batch_eval_boundary=False)
        if case == "missing_stamp":
            del frame["ws_message"]["sending_ts_ms"]
        r.consume(frame,OPEN+timedelta(seconds=180.1))
        if case == "temporary_cross":
            send(r,180.15)
        send(r,180.4)
    fast = a["exec_fast"].scoreboard()
    assert fast["unknown_buys"] == int(case == "missing_stamp")
    assert (D(fast["at_risk"]) > 0) == (case != "missing_stamp")


@pytest.mark.parametrize("post_close", [False, True])
def test_last_second_sale_drains_before_rotation(tmp_path, execution, monkeypatch, post_close):
    from kalshi_btc_lab.quiet_worker import Tape
    a,r = execution
    warm(r)
    send(r,180.25)
    send(r,899)
    folder = tmp_path / f"date={OPEN.date()}" / f"market={MARKET['ticker']}"
    folder.mkdir(parents=True)
    path = folder / "orderbook_ws.jsonl"
    path.touch()
    if post_close:
        end = dict(snapshot(900.01), ticker_active=False, eval_fee_confirmed=False)
        path.write_text(json.dumps(end) + "\n")
    clock = [OPEN+timedelta(seconds=900.05)]
    monkeypatch.setattr("kalshi_btc_lab.quiet_worker.utc_now",lambda:clock[0])
    tape = Tape()
    try:
        assert not r.ready_to_rotate(tape,tmp_path,tmp_path/"gap.json",clock[0])
        assert a["exec_fast"].broker.has_active_orders
        clock[0] = OPEN+timedelta(seconds=900.8)
        assert r.ready_to_rotate(tape,tmp_path,tmp_path/"gap.json",clock[0])
        assert a["exec_fast"].scoreboard()["trades"] == 1
        assert a["exec_fast"].scoreboard()["unknown_sales"] == 0
    finally:
        tape.close()


def test_rejected_preopen_frame_cannot_disqualify_the_upcoming_round(execution):
    a, r = execution
    r.consume(dict(snapshot(-.25), ticker_active=False), OPEN)
    send(r, 6)
    warm(r)
    assert r.gaps == 0 and r.complete
    assert a["exec_fast"].scoreboard()["attempts"] == 1


def test_historical_damage_does_not_count_as_new_gaps_on_restart(tmp_path, monkeypatch):
    from kalshi_btc_lab.quiet_worker import Tape
    folder = tmp_path / f"date={OPEN.date()}" / f"market={MARKET['ticker']}"
    folder.mkdir(parents=True)
    path = folder / "orderbook_ws.jsonl"
    restart = OPEN + timedelta(seconds=300)
    monkeypatch.setattr("kalshi_btc_lab.quiet_worker.utc_now", lambda:restart + timedelta(seconds=1))
    path.write_text("bad line\n" + json.dumps(snapshot(210)) + "\n{}\n" +
                    json.dumps(snapshot(209)) + "\n" + json.dumps(snapshot(300.25)) + "\n")
    current = TrialRound(MARKET,[],started_at=restart)
    tape = Tape()
    try:
        tape.drain(current,tmp_path,tmp_path/"gap.json")
        assert current.samples == 1 and current.gaps == 0
        with path.open("a") as out:
            out.write("bad line\n")
        tape.drain(current,tmp_path,tmp_path/"gap.json")
        assert current.gaps == 1 and current.last is None
    finally:
        tape.close()


def test_ledger_failure_during_gap_cannot_take_down_other_accounts(execution, monkeypatch):
    a,r = execution
    warm(r)

    def locked(*args):
        raise sqlite3.OperationalError("synthetic lock")

    monkeypatch.setattr(a["exec_fast"], "interrupt", locked)
    r.gap()
    r.gap()
    send(r,180.5)
    assert a["exec_fast"].state == "error"
    assert a["exec_reference"].broker.cash_balance_usd < 2000


def test_delayed_high_bid_rules_out_entry_but_does_not_count_as_fresh(execution):
    a,r = execution
    send(r,155)
    r.consume(snapshot(156,bid=".97",ask=".971"), OPEN + timedelta(seconds=157.75))
    assert r.quotes.peaks["yes"] == .97 and r.delayed == 1 and not r.quotes.mids
    for t in range(158,181):
        send(r,t)
    assert r.complete and r.samples == 24
    assert not any(account.broker.orders for account in a.values())


def test_rollover_and_settlement_errors_are_local_to_affected_account(execution, monkeypatch):
    a,r = execution
    warm(r)
    send(r,180.25)
    send(r,181.25)
    send(r,181.50)
    now = OPEN + timedelta(seconds=902)
    reference, fast, checked = a["exec_reference"], a["exec_fast"], a["exec_check"]
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
    db.execute("INSERT INTO markets VALUES(?,?,?,?,?)",
               (MARKET["ticker"],"finalized",MARKET["close_time"],MARKET["close_time"],"yes"))

    def locked(*args):
        raise sqlite3.OperationalError("synthetic")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(reference.broker,"expire_stale_orders",locked)
            patch.setattr(fast,"settle",locked)
            rotate_accounts(r.accounts,now,r)
            settle_open(db,r.accounts,now,r)
            assert r.failed == {id(reference), id(fast)}
            assert reference.state == fast.state == "error"
            assert fast.scoreboard()["open"] == reference.scoreboard()["open"] == 1
            assert checked.scoreboard()["wins"] == 1
        recovered = TrialRound(MARKET,r.accounts,started_at=now)
        rotate_accounts(r.accounts,now,recovered)
        for _ in range(2):
            settle_open(db,r.accounts,now,recovered)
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


@pytest.mark.parametrize("price,ask,won", [(".97",".971",True), (".60",".61",False)])
def test_control_only_winner_and_loser_with_skip_reasons(execution, tmp_path, price, ask, won):
    a, r = execution
    a["exec_100"].broker.cash_balance_usd = D("15")
    warm(r)
    send(r, 180.25)
    send(r, 181.25, bid=price, ask=ask)
    send(r, 181.50, bid=price, ask=ask)
    accounts = list(a.values())
    health = PracticeHealth(tmp_path)
    try:
        health.observe(r)
        assert all(not item["control_only"]["count"]
                   for item in comparison(accounts, current_ticker=MARKET["ticker"], health=health))
        results = {item["key"]:item for item in comparison(accounts, health=health)}
        for key, reason in [("exec_check","recheck"), ("exec_100","cash")]:
            row = results[key]
            assert row["paired"] == 0 and D(row["control_net"]) == 0
            only = row["control_only"]
            assert only["count"] == only["reasons"][reason]["count"] == 1
            assert D(only["net"]) == D(results["exec_reference"]["net"])
            assert (D(only["net"]) > 0) is won
    finally:
        health.close()


def test_size_comparison_counts_trade_after_control_runs_short(batch):
    _, a, r = batch
    a["size_100"].broker.cash_balance_usd = D(50)
    warm(r)
    send(r, 181)
    for second in (182,183):
        send(r, second, bid=".97", ask=".971")
    results = {item["key"]:item for item in comparison(list(a.values()))}
    assert results["size_5"]["own_only"]["count"] == 1
    assert D(results["size_5"]["own_only"]["net"]) > 0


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
        page = client.get("/").get_data(as_text=True)
        menu = page.split('<select id="quiet-group"', 1)[1].split("</select>", 1)[0]
        assert '<option value="combined" selected>Show all 37 accounts</option>' in menu
        assert menu.count(" selected") == 1
        assert 'value="first"' in menu and 'value="execution"' in menu
        assert '<option value="all">All 25 new tests</option>' in menu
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
