"""Recipe tests on made-up prices. No exchange, no real account, no network."""
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3

import pytest

from kalshi_btc_lab.economics import net_buy_cost
from kalshi_btc_lab.lab_plan import atomic, read
from kalshi_btc_lab.quiet_worker import rotate_accounts, settle_open
from kalshi_btc_lab.recipe_tests import plan as rules
from kalshi_btc_lab.recipe_tests.engine import Game, Test
from kalshi_btc_lab.recipe_tests.worker import Worker
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso

from test_quiet_trials import MARKET, OPEN, send, snapshot

T, END = MARKET["ticker"], OPEN + timedelta(minutes=15)
IDS = ("a" * 24, "b" * 24, "c" * 24, "d" * 24)
ASK = dict(slots=[dict(key="settle", cash="100", size=5)], cap="6", days=7)


def ask(*slots, cap=None, days=7):
    return dict(slots=[dict(key=k, cash=c, size=n) for k, c, n in slots], cap=cap, days=days)


@pytest.fixture
def make(tmp_path):
    made = []
    (tmp_path / "report").mkdir()

    def build(*slots, cap=None, key=IDS[0], now=OPEN):
        test = Test(tmp_path, rules.freeze(rules.settings(ask(*slots, cap=cap)), key, OPEN - timedelta(minutes=1)), now)
        made.append(test)
        return test
    yield build
    for test in made:
        test.close()


def begin(*tests, started_at=OPEN, first=1, last=181, **opts):
    game = Game(MARKET, [s for t in tests for s in t.slots], started_at=started_at)
    for second in range(first, last):
        send(game, second, **opts)
    return game


def buy(game, second=181, **opts):
    """See the signal, check it, send the order and let it arrive."""
    for step in (0, 1.25, 1.5, 2):
        send(game, second + step, **opts)


def finish(*tests, game, result="yes", at=None):
    now = END + timedelta(seconds=1)
    send_until_close(game)
    rotate_accounts(game.accounts, now, None)
    for test in tests:
        test.collect(T, END, game)
    if result:
        settle(*tests, result=result)


def send_until_close(game):
    last = (game.last_sample - OPEN).total_seconds()
    while last < 899:
        last = min(last + 4, 899)
        send(game, last)


def settle(*tests, result="yes", now=END + timedelta(minutes=2)):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
        db.execute("INSERT INTO markets VALUES(?,?,?,?,?)", (T, "finalized", utc_iso(END), utc_iso(END + timedelta(minutes=1)), result))
        for test in tests:
            test.give_up(now)
            settle_open(db, test.slots, now)
            test.settle_late(now)


# Settings and preview


@pytest.mark.parametrize("change,field", [
    (dict(slots=[]), "count"), (dict(slots=ASK["slots"] * 5), "count"), (dict(days=14), "days"), (dict(days=True), "days"),
    (dict(cap="0"), "cap"), (dict(cap="-1"), "cap"), (dict(cap="NaN"), "cap"), (dict(cap="1.234"), "cap"), (dict(cap=6), "cap"),
    (dict(slots=[dict(key="slow", cash="1", size=1)]), "key1"), (dict(slots=[dict(key="half", cash="1", size=1)]), "key1"),
    (dict(slots=[dict(key="settle", cash="", size=1)]), "cash1"), (dict(slots=[dict(key="settle", cash="1e3", size=1)]), "cash1"),
    (dict(slots=[ASK["slots"][0], dict(key="settle", cash="5", size=101)]), "size2"),
    (dict(slots=[dict(key="settle", cash="5", size=True)]), "size1"), (dict(slots=[dict(key="settle", cash="5")]), None), (dict(x=1), None)])
def test_settings_say_which_field_is_wrong(change, field):
    with pytest.raises(rules.Refused) as wrong:
        rules.settings({**ASK, **change})
    assert wrong.value.field == field and str(wrong.value).endswith(".")


def test_all_35_live_recipes_and_no_others():
    assert len(rules.RECIPES) == 35 and not {"slow", "half"} & rules.RECIPES.keys()
    assert rules.settings(ASK)["cap"] == "6.00" and rules.settings({**ASK, "cap": None})["cap"] is None


def test_preview_uses_the_real_fee_and_shows_the_cushion_apart():
    p = rules.preview("settle", "100", 5, "6")
    assert (p["price"], p["tickets"], p["fee"]) == (D(".95"), D("4.75"), net_buy_cost(D(".95"), D(5)) - D("4.75"))
    assert p["cost"] == D("4.7667") and p["win"] == D(".2333") and p["cushion"] == D(".0105") and p["block"] is None
    assert p["need"] == p["cost"] + p["cushion"]
    assert rules.preview("settle", "4.77", 5, "6")["block"] == "cash"  # The cushion must fit too.
    assert rules.preview("settle", "100", 5, "4.77")["block"] == "cap"
    assert rules.preview("lower_settle", "100", 5, None)["price"] == D(".89")  # Never a price the recipe would refuse.


@pytest.mark.parametrize("size", [1, 5, 100])
def test_preview_never_shows_a_buy_the_recipe_would_skip(size):
    for key, recipe in rules.RECIPES.items():
        p, goal = rules.preview(key, "1000", size, None), recipe.entry.target_roi
        assert p["low"] <= p["price"] <= p["high"]
        # A sale at the highest price anyone can offer, 99.9 cents, must still reach the goal after fees.
        reaches = goal is None or D(".999") * size >= p["cost"] * (1 + D(str(goal)))
        assert p["block"] == "goal" or reaches, key
    assert rules.preview("goal_7", "100", 5, None)["price"] < D(".93") and rules.preview("goal_7", "100", 5, None)["block"] is None


# The mailbox


@pytest.fixture
def box(tmp_path):
    inbox, report = tmp_path / "inbox", tmp_path / "report"
    inbox.mkdir()
    report.mkdir()

    def say(now, tests=(), **changes):
        atomic(report / "status.json", dict(dict(at=utc_iso(now), rules=rules.RULES, tests=[dict(id=i, finished=f) for i, f in tests]), **changes))
    return inbox, report, say


def test_three_tests_at_once_and_pressing_start_twice_makes_one(box):
    inbox, report, say = box
    now = OPEN - timedelta(minutes=5)
    with pytest.raises(rules.Busy):
        rules.request_start(inbox, report, IDS[0], ASK, now)
    assert not list(inbox.glob("*.json"))
    say(now)
    first = rules.request_start(inbox, report, IDS[0], ASK, now)
    assert first["start"] == utc_iso(OPEN) and first["end"] == utc_iso(OPEN + timedelta(days=7))
    assert rules.request_start(inbox, report, IDS[0], ASK, now + timedelta(seconds=9)) == first
    for change in (dict(days=1), dict(cap=None), dict(slots=[dict(key="settle", cash="100", size=50)])):
        with pytest.raises(rules.Busy, match="other settings"):  # Never answer yes to settings that were not saved.
            rules.request_start(inbox, report, IDS[0], {**ASK, **change}, now)
    for key in IDS[1:3]:
        rules.request_start(inbox, report, key, ASK, now)
    with pytest.raises(rules.Busy, match="Three tests"):
        rules.request_start(inbox, report, IDS[3], ASK, now)
    say(now, [(IDS[0], True)])
    assert rules.request_start(inbox, report, IDS[3], ASK, now)["id"] == IDS[3]
    for bad in ("../" + "a" * 21, "A" * 24, "", None):
        with pytest.raises(rules.Refused):
            rules.request_start(inbox, report, bad, ASK, now)


@pytest.mark.parametrize("change", [dict(at=utc_iso(OPEN - timedelta(minutes=1))), dict(at=utc_iso(OPEN + timedelta(minutes=1))), dict(rules="old")])
def test_a_quiet_or_updated_worker_refuses_new_tests(box, change):
    inbox, report, say = box
    say(OPEN, **change)
    with pytest.raises(rules.Busy, match="paused"):
        rules.request_start(inbox, report, IDS[0], ASK, OPEN)


def test_a_test_starts_with_a_whole_game_and_stops_after_one(box):
    inbox, report, say = box
    late = OPEN - timedelta(seconds=9)
    say(late)
    plan = rules.request_start(inbox, report, IDS[0], ASK, late)
    assert plan["start"] == utc_iso(END)  # Nine seconds is not enough time to get ready.
    inside = END + timedelta(minutes=4)
    say(inside, [(IDS[0], False)])
    stop = rules.request_stop(inbox, report, IDS[0], inside)
    assert stop["end"] == utc_iso(END + timedelta(minutes=15)) == utc_iso(rules.final_end(inbox, plan))
    say(inside + timedelta(minutes=30), [(IDS[0], False)])
    assert rules.request_stop(inbox, report, IDS[0], inside + timedelta(minutes=30)) == stop
    with pytest.raises(rules.Refused):
        rules.request_stop(inbox, report, IDS[1], inside)


def test_stopping_before_the_start_cancels(box, tmp_path):
    inbox, report, say = box
    now = OPEN - timedelta(minutes=5)
    say(now)
    plan = rules.request_start(inbox, report, IDS[0], ASK, now)
    stop = rules.request_stop(inbox, report, IDS[0], now)
    assert stop["end"] == plan["start"]
    with closing(Test(tmp_path, plan, now)) as test:
        test.end = rules.final_end(inbox, plan)
        through, finished = test.due(now, None)
        test.publish(through, finished, now)
        assert finished and test.state(now) == "cancelled" and test.result["expected"] == 0


# Playing a game


def test_a_full_buy_a_win_and_what_it_cost(make):
    test = make(("settle", "100", 5), cap="6")
    game = begin(test)
    buy(game)
    now = test.live(game)["slots"][0]
    assert now["event"]["state"] == "held" and now["event"]["qty"] == "5" and D(now["event"]["price"]) == D(".92")
    cost = net_buy_cost(D(".92"), D(5))
    assert D(now["cash"]) == 100 - cost and D(now["held"]) == cost
    finish(test, game=game)
    row = test.summary(END)["slots"][0]
    assert D(row["net"]) == 5 - cost and row["wins"] == 1 and row["buys"] == 1 and row["tried"] == row["qty"] == "5"
    assert test.games[T]["gap"] is False and test.summary(END)["counted"] == 1


def test_a_partial_buy_keeps_only_what_was_filled(make):
    test = make(("settle", "100", 50))
    game = begin(test)
    for step in (0, 1.25):
        send(game, 181 + step)
    send(game, 182.4, size="20")
    send(game, 184, size="20")
    event = test.live(game)["slots"][0]["event"]
    assert D(event["qty"]) == 20 and event["tried"] == "50" and event["state"] == "held"
    finish(test, game=game, result="no")
    row = test.summary(END)["slots"][0]
    assert D(row["net"]) == -net_buy_cost(D(".92"), D(20)) and row["losses"] == 1


@pytest.mark.parametrize("cash,cap,state", [("4.60", None, "cash"), ("100", "4.60", "cap")])
def test_too_little_money_is_a_skip(make, cash, cap, state):
    test = make(("settle", cash, 5), cap=cap)
    game = begin(test)
    buy(game)
    event = test.live(game)["slots"][0]["event"]
    assert event["state"] == state
    assert not test.slots[0].broker.orders


def test_the_game_limit_counts_an_earlier_buy_even_after_its_sale(make):
    test = make(("goal_1", "100", 5), ("settle", "100", 5), cap="8")
    game = begin(test)
    buy(game)
    assert test.live(game)["slots"][0]["event"]["state"] == "held"
    for second in (184, 184.5, 185):
        send(game, second, bid=".959", ask=".960")
    assert test.live(game)["slots"][0]["event"]["state"] == "closed"
    buy(game, 186)
    assert test.live(game)["slots"][1]["event"]["state"] in ("cap", "skip")
    assert not test.slots[1].broker.orders


def test_one_order_per_game_filled_or_not(make):
    test = make(("settle", "100", 5))
    game = begin(test)
    for step in (0, 1.25):
        send(game, 181 + step)
    send(game, 182.4, bid=".929", ask=".930")  # The price moved away before the order arrived.
    send(game, 184, bid=".929", ask=".930")
    assert test.live(game)["slots"][0]["event"]["state"] == "miss"
    buy(game, 190)
    assert len(test.slots[0].broker.orders) == 1 and test.slots[0].broker.available_cash_usd == 100


def test_a_changed_price_during_the_check_sends_nothing(make):
    test = make(("settle", "100", 5))
    game = begin(test)
    send(game, 181)
    send(game, 182.25, bid=".929", ask=".930")
    assert not test.slots[0].broker.orders and test.slots[0].missed_check


@pytest.mark.parametrize("first,counts", [(1, True), (4, True), (6, False), (60, False)])
def test_a_late_opening_is_never_bought(make, first, counts):
    test = make(("settle", "100", 5))
    game = begin(test, first=first)
    buy(game)
    assert bool(test.slots[0].broker.orders) is counts and test.live(game)["counts"] is counts
    finish(test, game=game)
    assert test.games[T]["issue"] == (None if counts else "late")


def test_a_changed_fee_means_skip_but_watching_goes_on(make):
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game, multiplier="2")
    assert not test.slots[0].broker.orders and test.live(game)["slots"][0]["event"]["state"] == "fee"
    buy(game, 184)  # Back to normal, with a full history of prices.
    assert test.live(game)["slots"][0]["event"]["state"] == "held"
    before = len(test.slots[0].broker.orders)
    send(game, 200, bid=".85", ask=".86", multiplier="2")
    assert len(test.slots[0].broker.orders) == before


def test_a_fee_change_while_an_order_travels_makes_it_unknown(make):
    test = make(("settle", "100", 5))
    game = begin(test)
    for step in (0, 1.25):
        send(game, 181 + step)
    assert test.slots[0].broker.has_active_orders
    send(game, 182.3, multiplier="2")
    event = test.live(game)["slots"][0]["event"]
    assert event["state"] == "unknown" and not test.slots[0].broker.has_active_orders
    # Every price came through, but nobody knows what that order did.
    send_until_close(game)
    test.collect(T, END, game)
    assert not test.games[T]["gap"] and test.games[T]["issue"] == "order" and test.summary(END)["counted"] == 0


@pytest.mark.parametrize("second,opts,code", [
    (100, {}, "early"), (183, dict(bid=".700", ask=".710"), "price"), (183, dict(bid=".915", ask=".930"), "thin"),
    (183, dict(bid=".970", ask=".980"), "price")])
def test_every_skip_has_a_reason(make, second, opts, code):
    test = make(("settle", "100", 5))
    slot = test.slots[0]
    game = begin(test, last=min(second, 180))
    send(game, second, **opts)
    slot.watch(game, OPEN + timedelta(seconds=second))
    assert slot.seeing["code"] == code and slot.event(T)["look"]["code"] == code
    if code == "price":
        assert D(slot.seeing["ask"]) == D(opts["ask"])


def test_the_kept_reason_is_the_closest_look(make):
    test = make(("settle", "100", 5))
    slot = test.slots[0]
    game = begin(test, last=181, bid=".700", ask=".710")
    slot.watch(game, OPEN + timedelta(seconds=180))
    send(game, 182, bid=".915", ask=".930")
    slot.watch(game, OPEN + timedelta(seconds=182))
    best = slot.look["code"]
    send(game, 183, bid=".700", ask=".710")
    slot.watch(game, OPEN + timedelta(seconds=183))
    assert slot.seeing["code"] == "price" and slot.look["code"] == best != "price"


# Separate tests, restarts and missing results


def test_stopping_one_of_three_identical_tests_changes_nothing_else(tmp_path, make):
    def play(count):
        home = tmp_path / f"run{count}"
        (home / "report").mkdir(parents=True)
        plan = rules.freeze(rules.settings(ask(("goal_1", "100", 5), ("settle", "50", 5), cap="12")), IDS[0], OPEN - timedelta(minutes=1))
        tests = [Test(home, dict(plan, id=i), OPEN) for i in IDS[:count]]
        try:
            game = begin(*tests)
            buy(game)
            tests[-1].end = END  # Asked to stop after this game.
            buy(game, 186)
            finish(*tests, game=game)
            return [dict(t.games) for t in tests], [t.summary(END)["slots"] for t in tests]
        finally:
            for test in tests:
                test.close()
    alone, three = play(1), play(3)
    assert three[0] == alone[0] * 3 and three[1] == alone[1] * 3


def test_one_broken_wallet_leaves_the_others_alone(make, monkeypatch):
    first, second = make(("settle", "100", 5)), make(("settle", "100", 5), key=IDS[1])
    game = begin(first, second)
    monkeypatch.setattr(first.slots[0].broker, "submit_buy_ioc", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError()), raising=False)
    first.store.close()
    buy(game)
    assert id(first.slots[0]) in game.failed and second.live(game)["slots"][0]["event"]["state"] == "held"
    assert first.live(game)["slots"][0]["failed"] and not second.live(game)["slots"][0]["failed"]


def test_restart_keeps_the_wallet_marks_the_game_and_never_buys_twice(make, tmp_path):
    before = make(("settle", "100", 5), ("goal_1", "100", 5))
    game = begin(before)
    buy(game)
    cash = [s.broker.available_cash_usd for s in before.slots]
    orders = [len(s.broker.orders) for s in before.slots]
    assert cash[0] < 100
    before.close()
    again = Test(tmp_path, before.plan, OPEN + timedelta(seconds=200))
    with closing(again):
        assert [s.broker.available_cash_usd for s in again.slots] == cash
        later = Game(MARKET, again.slots, started_at=OPEN + timedelta(seconds=200))
        for second in range(201, 300):
            send(later, second)
        assert [len(s.broker.orders) for s in again.slots] == orders
        finish(again, game=later)
        assert again.games[T]["gap"] and again.games[T]["issue"] == "restart"
        assert again.games[T]["slots"][0]["state"] == "closed" and again.summary(END)["counted"] == 0
        assert D(again.summary(END)["slots"][0]["net"]) > 0  # Not compared, but the wallet still counts it.


def test_restart_while_an_order_travels_is_unknown_not_repeated(make, tmp_path):
    before = make(("settle", "100", 5))
    game = begin(before)
    for step in (0, 1.25):
        send(game, 181 + step)
    before.close()
    with closing(Test(tmp_path, before.plan, OPEN + timedelta(seconds=183))) as again:
        assert again.slots[0].event(T)["state"] == "unknown" and again.recover == {T}
        assert again.slots[0].broker.available_cash_usd == 100


def test_a_missing_result_holds_the_money_a_day_then_stays_spent(make):
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game)
    cost = net_buy_cost(D(".92"), D(5))
    finish(test, game=game, result=None)
    assert test.pending == {T}
    settle(test, result=None, now=END + timedelta(hours=23))
    assert test.pending == {T} and test.live(None)["slots"][0]["held"] == str(cost)
    settle(test, result=None, now=END + timedelta(hours=25))
    event = test.games[T]["slots"][0]
    row = test.summary(END)["slots"][0]
    assert event["state"] == "unknown" and not test.pending and D(row["net"]) == -cost and D(row["locked"]) == cost
    assert test.games[T]["issue"] == "result" and test.summary(END)["counted"] == 0
    settle(test, result="yes", now=END + timedelta(hours=30))
    assert test.games[T]["slots"][0] == event


def test_changed_rules_end_a_test_without_opening_its_wallet(make, tmp_path, monkeypatch):
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game)
    finish(test, game=game)
    test.publish(END, False, END + timedelta(minutes=2))
    saved = deepcopy(test.result)
    test.close()
    monkeypatch.setattr("kalshi_btc_lab.recipe_tests.engine.RULES", "new")
    with closing(Test(tmp_path, test.plan, END + timedelta(minutes=3))) as old:
        assert old.store is None and old.finished and old.state(END) == "interrupted"
        assert old.result["slots"] == saved["slots"] and read(old.output)["finished"]


@pytest.mark.parametrize("when", ["holding", "waiting", "sent", "settled"])
def test_an_update_never_gives_spent_money_back(make, tmp_path, monkeypatch, when):
    test = make(("settle", "100", 5), ("stop_only", "50", 5))
    test.publish(OPEN, False, OPEN)
    game = begin(test)
    if when == "sent":
        for step in (0, 1.25):
            send(game, 181 + step)
        assert test.slots[0].broker.has_active_orders
    else:
        buy(game)
        buy(game, 184)  # Slots take turns, so the second one buys now.
    if when == "waiting":
        finish(test, game=game, result=None)
        test.publish(END, False, END + timedelta(minutes=2))
    elif when == "settled":  # Paid out, and the app stopped before it wrote that down.
        send_until_close(game)
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
            db.execute("INSERT INTO markets VALUES(?,?,?,?,?)", (T, "finalized", utc_iso(END), utc_iso(END + timedelta(minutes=1)), "yes"))
            settle_open(db, test.slots, END + timedelta(minutes=2))
    wallets = [s.broker.available_cash_usd + s.broker.reserved_cash_usd for s in test.slots]
    test.close()
    before = {p: p.read_bytes() for p in tmp_path.glob("*.sqlite3")}
    monkeypatch.setattr("kalshi_btc_lab.recipe_tests.engine.RULES", "new")
    if when in ("holding", "waiting"):  # Both slots bought. Neither purchase may hide the other.
        assert all(D(100 - 50 * i) - w > 4 for i, w in enumerate(wallets))
    for _ in range(2):  # A second restart changes nothing.
        with closing(Test(tmp_path, test.plan, END + timedelta(minutes=3))) as old:
            rows = old.result["slots"]
            assert old.state(END) == "interrupted" and [D(s["cash"]) + D(s["net"]) for s in rows] == wallets
            assert old.result["issues"] == {"update": 1} and old.result["counted"] == 0
            game_saved = next(iter(read(next(old.path.glob("games-*.json"))).values()))
            assert game_saved["slots"][0]["state"] == ("closed" if when == "settled" else "unknown")
            assert (D(rows[0]["locked"]) > 0) == (when in ("holding", "waiting"))
    assert {p: p.read_bytes() for p in tmp_path.glob("*.sqlite3")} == before


def test_an_update_uses_the_saved_games_when_the_totals_are_older(make, tmp_path, monkeypatch):
    test = make(("settle", "100", 5))
    test.publish(OPEN, False, OPEN)
    game = begin(test)
    buy(game)
    finish(test, game=game)
    test.write_games()  # The app stopped here, before it added up.
    net = test.games[T]["slots"][0]["net"]
    test.close()
    monkeypatch.setattr("kalshi_btc_lab.recipe_tests.engine.RULES", "new")
    with closing(Test(tmp_path, test.plan, END + timedelta(minutes=3))) as old:
        assert D(net) > 0 and old.result["slots"][0]["net"] == net and old.result["counted"] == 1 and old.result["through"] == utc_iso(END)


@pytest.mark.parametrize("sold,back", [("0", "0"), ("3", "2.82"), ("4", "4.90")])
def test_early_sales_count_even_when_the_last_result_never_comes(make, sold, back):
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game)
    finish(test, game=game, result=None)
    event = test.games[T]["slots"][0]
    event.update(state="unknown", reason="unconfirmed_result", received=back, left=str(5 - int(sold)))
    row = test.summary(END)["slots"][0]
    cost = D(event["cost"])
    assert D(row["net"]) == D(back) - cost and row["finished"] == 0 and D(row["locked"]) == max(D(0), cost - D(back))


@pytest.mark.parametrize("version", ["same", "new"])
def test_a_missing_wallet_is_never_replaced(make, tmp_path, monkeypatch, version):
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game)
    finish(test, game=game, result="no")
    test.publish(END, False, END + timedelta(minutes=2))
    test.close()
    saved = test.output.read_bytes()
    for path in tmp_path.glob("*.sqlite3*"):
        path.unlink()
    if version == "new":
        monkeypatch.setattr("kalshi_btc_lab.recipe_tests.engine.RULES", "new")
    with pytest.raises(OSError, match="missing"):
        Test(tmp_path, test.plan, END + timedelta(minutes=3))
    assert not list(tmp_path.glob("*.sqlite3")) and test.output.read_bytes() == saved


@pytest.mark.parametrize("version", ["same", "new"])
@pytest.mark.parametrize("old", ["empty", "backup"])
def test_an_older_wallet_is_refused(make, tmp_path, monkeypatch, version, old):
    test = make(("settle", "100", 5))
    wallet = next(tmp_path.glob("*.sqlite3"))
    with closing(sqlite3.connect(wallet)) as db, closing(sqlite3.connect(tmp_path / "backup")) as copy:
        db.backup(copy)  # Before it bought anything.
    game = begin(test)
    buy(game)
    finish(test, game=game, result="no")
    test.publish(END, False, END + timedelta(minutes=2))
    test.close()
    whole = Test(tmp_path, test.plan, END + timedelta(minutes=3))  # The real wallet opens.
    assert whole.slots
    whole.close()
    for path in tmp_path.glob("*.sqlite3-*"):
        path.unlink()
    wallet.write_bytes((tmp_path / "backup").read_bytes() if old == "backup" else b"")
    if version == "new":
        monkeypatch.setattr("kalshi_btc_lab.recipe_tests.engine.RULES", "new")
    from kalshi_btc_lab.recipe_tests.worker import TROUBLE
    with pytest.raises(TROUBLE):
        Test(tmp_path, test.plan, END + timedelta(minutes=3))
    assert not read(test.output)["finished"]


def test_a_wallet_from_before_a_sale_is_refused(make, tmp_path):
    test = make(("goal_1", "100", 5))
    wallet = next(tmp_path.glob("*.sqlite3"))
    game = begin(test)
    buy(game)
    with closing(sqlite3.connect(wallet)) as db, closing(sqlite3.connect(tmp_path / "backup")) as copy:
        db.backup(copy)  # It has the purchase but not the sale.
    for second in (184, 184.5, 185):
        send(game, second, bid=".959", ask=".960")
    assert test.live(game)["slots"][0]["event"]["state"] == "closed"
    finish(test, game=game)
    test.publish(END, False, END + timedelta(minutes=2))
    test.close()
    with closing(Test(tmp_path, test.plan, END + timedelta(minutes=3))) as whole:
        assert whole.slots
    for path in tmp_path.glob("*.sqlite3-*"):
        path.unlink()
    wallet.write_bytes((tmp_path / "backup").read_bytes())
    with pytest.raises(OSError, match="older"):
        Test(tmp_path, test.plan, END + timedelta(minutes=3))


@pytest.mark.parametrize("result", ["yes", "no"])
def test_a_wallet_ahead_of_its_report_opens(make, tmp_path, result):
    # The result reached the wallet, and the app stopped before it wrote the game down again.
    test = make(("settle", "100", 5))
    game = begin(test)
    buy(game)
    finish(test, game=game, result=None)
    test.publish(END, False, END + timedelta(minutes=1))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
        db.execute("INSERT INTO markets VALUES(?,?,?,?,?)", (T, "finalized", utc_iso(END), utc_iso(END + timedelta(minutes=1)), result))
        settle_open(db, test.slots, END + timedelta(minutes=2))
    test.close()
    assert test.output.exists()
    with closing(Test(tmp_path, test.plan, END + timedelta(minutes=3))) as again:
        again.settle_late(END + timedelta(minutes=3))
        assert again.games[T]["slots"][0]["state"] == "closed" and not again.pending


def test_a_stopped_test_that_cannot_open_gives_its_place_back(tmp_path):
    inbox, report = tmp_path / "inbox", tmp_path / "report"
    inbox.mkdir()
    report.mkdir()
    say = lambda now, stuck=(): atomic(report / "status.json", dict(at=utc_iso(now), rules=rules.RULES, tests=[], unopened=list(stuck)))
    say(OPEN)
    for key in IDS[:3]:
        rules.request_start(inbox, report, key, ASK, OPEN)
    say(OPEN, IDS[:1])
    with pytest.raises(rules.Busy):
        rules.request_start(inbox, report, IDS[3], ASK, OPEN)
    rules.request_stop(inbox, report, IDS[0], OPEN)
    later = OPEN + timedelta(minutes=31)
    say(later)  # Stopped, but its wallet is open again. It may still wait for a result.
    with pytest.raises(rules.Busy):
        rules.request_start(inbox, report, IDS[3], ASK, later)
    say(later, IDS[:1])
    assert rules.request_start(inbox, report, IDS[3], ASK, later)


def test_a_restart_after_a_day_cannot_change_the_money(make, tmp_path):
    # The worker went away with the game still open, then came back to a winning result that had just been posted.
    for collected in (True, False):
        test = make(("settle", "100", 5), key=IDS[int(collected)])
        game = begin(test)
        buy(game)
        cost = net_buy_cost(D(".92"), D(5))
        if collected:
            finish(test, game=game, result=None)
            test.publish(END, False, END + timedelta(minutes=2))
        test.close()
        with closing(Test(tmp_path, test.plan, END + timedelta(hours=25))) as again:
            settle(again, result="yes", now=END + timedelta(hours=25))
            row = again.summary(END)["slots"][0]
            assert again.games[T]["slots"][0]["state"] == "unknown" and D(row["net"]) == -cost and again.slots[0].broker.available_cash_usd == 100 - cost
            assert not again.pending and not again.recover


def test_a_price_off_the_markets_grid_is_never_bought(make):
    for bid, ask, buys in ((".869", ".870", 1), (".874", ".875", 0)):  # Between 10 and 90 cents this market trades in whole cents.
        test = make(("lower_settle", "100", 5), key=IDS[buys])
        game = begin(test, bid=bid, ask=ask)
        buy(game, bid=bid, ask=ask)
        assert len(test.slots[0].broker.orders) == buys


def test_a_broken_slot_keeps_the_game_out_and_says_so(make):
    test = make(("settle", "100", 5), ("lower_settle", "100", 5))
    game = begin(test)
    game.fail_account(test.slots[1])
    buy(game)
    finish(test, game=game)
    saved, totals = test.games[T], test.summary(END + timedelta(minutes=30))
    assert saved["issue"] == "slot" and [s["state"] for s in saved["slots"]] == ["closed", "broken"]
    assert totals["counted"] == 0 and totals["issues"] == {"slot": 1} and totals["expected"] == 3 and totals["missed"] == 2


def test_an_early_partial_sale_keeps_what_is_left_and_who_won(make):
    for result, won in (("yes", True), ("no", False)):
        test = make(("goal_1", "100", 5), key=IDS[int(won)])
        game = begin(test)
        buy(game)
        send(game, 184, bid=".959", ask=".960")
        # It sees room to sell all five. Only two are wanted when its order arrives, and then the price falls away.
        frame = snapshot(184.2, bid=".959", ask=".960")
        frame["ws_message"]["msg"]["yes_dollars_fp"] = [[".959", "2"]]
        game.consume(frame, OPEN + timedelta(seconds=184.2))
        send(game, 184.5, bid=".700", ask=".710")
        event = test.live(game)["slots"][0]["event"]
        assert event["state"] == "held" and D(event["left"]) == 3 and event["won"] is None and D(event["received"]) > 0
        rotate_accounts(game.accounts, END, None)
        test.collect(T, END, game)
        settle(test, result=result)
        event = test.games[T]["slots"][0]
        assert event["won"] is won and D(event["left"]) == 0 and D(event["received"]) > 0


def test_the_rules_include_every_file_that_decides():
    source = (Path(rules.__file__)).read_text(encoding="utf-8")
    assert '("plan", "engine", "worker")' in source


# The worker


@pytest.fixture
def recorder(tmp_path):
    root = tmp_path / "input"
    (root / "state").mkdir(parents=True)
    store = OperationalStore(root / "state/kalshi_lab.sqlite3")
    store.close()

    def add(ticker, opened, status="active", result=None):
        with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as db, db:
            have = {r[1] for r in db.execute("PRAGMA table_info(markets)")}
            row = dict(ticker=ticker, series_ticker="KXBTC15M", event_ticker=ticker, status=status, open_time=utc_iso(opened).split(".")[0] + "Z",
                       close_time=utc_iso(opened + timedelta(minutes=15)).split(".")[0] + "Z", result=result,
                       settlement_ts=utc_iso(opened + timedelta(minutes=16)) if result else None,
                       price_ranges_json=json.dumps(MARKET["price_ranges"]), floor_strike_text="64000.00", strike_type="greater_or_equal")
            need = {r[1]: r[2] for r in db.execute("PRAGMA table_info(markets)") if r[3] and r[4] is None}
            row = {**{k: 0 if t in ("INTEGER", "REAL") else "" for k, t in need.items()}, **{k: v for k, v in row.items() if k in have}}
            db.execute(f"INSERT OR REPLACE INTO markets({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
            need = {r[1]: r[2] for r in db.execute("PRAGMA table_info(observed_markets)") if r[3] and r[4] is None}
            row = {**{k: 0 if t in ("INTEGER", "REAL") else "" for k, t in need.items()}, "ticker": ticker}
            db.execute(f"INSERT OR REPLACE INTO observed_markets({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
    return root, add


def test_worker_runs_survives_a_missing_recorder_and_restarts(tmp_path, recorder, monkeypatch, caplog):
    root, add = recorder
    home = tmp_path / "home"
    home.mkdir()
    before = OPEN - timedelta(minutes=2)
    add(T, OPEN)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        for key in IDS[:3]:
            rules.request_start(worker.inbox, worker.report, key, ASK, before)
        assert worker.step(before) and worker.game is None
        assert [t["state"] for t in worker.status(before)["tests"]] == ["scheduled"] * 3
        # The recorder's file goes away, then comes back.
        path = root / "state/kalshi_lab.sqlite3"
        path.rename(path.with_suffix(".gone"))
        worker.lost()
        assert worker.step(OPEN + timedelta(seconds=1)) and worker.game is None and "unavailable" in caplog.text
        path.with_suffix(".gone").rename(path)
        assert worker.step(OPEN + timedelta(seconds=2)) and worker.game.book.ticker == T and len(worker.game.accounts) == 3
        for second in range(2, 181):
            send(worker.game, second)
        buy(worker.game)
        atomic(worker.inbox / f"{IDS[1]}.stop", dict(id=IDS[1], end=utc_iso(END)))
        worker.step(OPEN + timedelta(seconds=190))
        status = worker.status(OPEN + timedelta(seconds=190))
        assert sorted(t["state"] for t in status["tests"]) == ["running", "running", "stopping"]
        assert all(t["slots"][0]["event"]["state"] == "held" for t in status["tests"])
        send_until_close(worker.game)
        assert worker.step(END + timedelta(seconds=4)) and worker.game is None
        add(T, OPEN, "finalized", "yes")
        worker.step(END + timedelta(minutes=2))
        status = {t["id"]: t for t in worker.status(END + timedelta(minutes=2))["tests"]}
        assert status[IDS[1]]["state"] == "stopped" and status[IDS[0]]["state"] == "running"
        results = [read(worker.report / i / "result.json") for i in IDS[:3]]
        assert len({json.dumps(r["slots"]) for r in results}) == 1 and D(results[0]["slots"][0]["net"]) > 0
    with closing(Worker(home, root, END + timedelta(minutes=3))) as worker:
        worker.step(END + timedelta(minutes=3))
        status = {t["id"]: t["state"] for t in worker.status(END + timedelta(minutes=3))["tests"]}
        assert status == {IDS[0]: "running", IDS[1]: "stopped", IDS[2]: "running"}
        assert [read(worker.report / i / "result.json")["slots"] for i in IDS[:3]] == [r["slots"] for r in results]


@pytest.mark.parametrize("trouble", ["closed", "changed", "gone"])
def test_a_game_that_live_would_drop_is_not_bought(tmp_path, recorder, trouble):
    root, add = recorder
    home, path = tmp_path / "home", root / "state/kalshi_lab.sqlite3"
    home.mkdir()
    before, at = OPEN - timedelta(minutes=2), lambda s: OPEN + timedelta(seconds=s)
    add(T, OPEN)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        rules.request_start(worker.inbox, worker.report, IDS[0], ASK, before)
        worker.step(before)
        worker.step(at(1))
        for second in range(1, 182):
            send(worker.game, second)
        slot = worker.game.accounts[0]
        assert slot.checking  # It liked the price and is checking it.
        if trouble == "closed":
            add(T, OPEN, "closed")
        elif trouble == "changed":
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE markets SET price_ranges_json=?", (json.dumps([dict(start="0.01", end="0.99", step="0.01")]),))
        else:
            worker.lost()
            path.rename(path.with_suffix(".gone"))
        worker.step(at(181.5))
        assert slot.checking is None and worker.game.gaps
        if trouble != "changed":
            assert worker.game.halted or worker.blind
            if trouble == "closed":
                add(T, OPEN)
            else:
                path.with_suffix(".gone").rename(path)
        worker.step(at(182.5))
        assert not worker.game.halted and not worker.blind
        for second in range(183, 260 if trouble != "gone" else 184):
            send(worker.game, second)
        if trouble != "gone":  # A short loss of the database can be made good. A dropped game cannot.
            assert not worker.game.complete and not slot.broker.orders
            assert not slot.changed_fee
        send_until_close(worker.game)
        worker.step(END + timedelta(seconds=4))
        test = worker.tests[IDS[0]]
        assert test.games[T]["issue"] == "gap" and test.result["counted"] == 0


def test_a_wallet_that_opens_late_never_claims_the_game_it_missed(tmp_path, recorder, monkeypatch):
    root, add = recorder
    home = tmp_path / "home"
    home.mkdir()
    before = OPEN - timedelta(minutes=2)
    add(T, OPEN)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        for key in IDS[:2]:
            rules.request_start(worker.inbox, worker.report, key, ASK, before)
        real = Test.__init__

        def stuck(self, home, plan, now):
            if plan["id"] == IDS[0]:
                raise OSError("busy")
            real(self, home, plan, now)
        monkeypatch.setattr(Test, "__init__", stuck)
        worker.step(before)
        worker.step(OPEN + timedelta(seconds=1))
        assert worker.status(before)["unopened"] == [IDS[0]] and len(worker.game.accounts) == 1
        monkeypatch.setattr(Test, "__init__", real)
        worker.step(OPEN + timedelta(seconds=2))
        assert not worker.retry and worker.status(OPEN + timedelta(seconds=2))["tests"][0]["ticker"] != worker.status(OPEN + timedelta(seconds=2))["tests"][1]["ticker"]
        send(worker.game, 3)
        send_until_close(worker.game)
        worker.step(END + timedelta(seconds=4))
        late, whole = (worker.tests[k] for k in IDS[:2])
        assert late.games == {} and late.result["missed"] == 1 and whole.result["missed"] == 0 and whole.result["counted"] == 1


def test_a_replaced_recorder_database_is_noticed_between_games(tmp_path, recorder):
    root, add = recorder
    home, path = tmp_path / "home", root / "state/kalshi_lab.sqlite3"
    home.mkdir()
    before = OPEN - timedelta(minutes=2)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        rules.request_start(worker.inbox, worker.report, IDS[0], ASK, before)
        worker.step(before)
        assert worker.markets is not None and worker.game is None
        # Restored from a backup. The old file still opens and still answers, so no error ever says so.
        path.with_name("new.sqlite3").write_bytes(path.read_bytes())
        path.with_name("new.sqlite3").replace(path)
        add(T, OPEN)
        worker.step(OPEN + timedelta(seconds=1))
        assert worker.game and worker.game.book.ticker == T


def test_expiry_does_not_need_the_recorders_database(tmp_path, recorder):
    root, add = recorder
    home, path = tmp_path / "home", root / "state/kalshi_lab.sqlite3"
    home.mkdir()
    before = OPEN - timedelta(minutes=2)
    add(T, OPEN)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        rules.request_start(worker.inbox, worker.report, IDS[0], dict(ASK, days=1), before)
        worker.step(before)
        worker.step(OPEN + timedelta(seconds=1))
        for second in range(1, 181):
            send(worker.game, second)
        buy(worker.game)
        send_until_close(worker.game)
        worker.step(END + timedelta(seconds=4))
        test = worker.tests[IDS[0]]
        assert test.pending == {T}
        worker.lost()
        path.unlink()
        worker.step(END + timedelta(hours=25))
        assert test.finished and test.result["slots"][0]["reasons"] == {"unknown": 1}
        assert D(test.result["slots"][0]["net"]) < 0 and test.result["missed"] == 95
        # Only the totals stay in memory.
        assert not test.slots and not test.games and test.store is None
        assert worker.status(END + timedelta(hours=25))["tests"][0]["state"] == "finished"


def test_one_test_that_cannot_save_does_not_stop_the_rest(tmp_path, recorder, monkeypatch):
    root, add = recorder
    home = tmp_path / "home"
    home.mkdir()
    before = OPEN - timedelta(minutes=2)
    add(T, OPEN)
    with closing(Worker(home, root, before)) as worker:
        atomic(worker.report / "status.json", worker.status(before))
        for key in IDS[:2]:
            rules.request_start(worker.inbox, worker.report, key, ASK, before)
        real = Test.publish
        monkeypatch.setattr(Test, "publish", lambda self, *a: (_ for _ in ()).throw(OSError("full")) if self.plan["id"] == IDS[0] else real(self, *a))
        worker.step(before)
        assert not (worker.report / IDS[0] / "result.json").exists() and (worker.report / IDS[1] / "result.json").exists()
        monkeypatch.setattr(Test, "publish", real)
        worker.step(before + timedelta(seconds=20))
        assert (worker.report / IDS[0] / "result.json").exists()


def test_study_fingerprints_never_move():
    from kalshi_btc_lab.discovery.design import VERSION
    from kalshi_btc_lab.favorites.rules import RULES as favorites
    from kalshi_btc_lab.lab_plan import RULES as lab
    assert lab == "5e1d4007e479742d37591dd17ec62c7928a15c49709c20156c00249c48bfd70d"
    assert favorites == "d319a9d45329960f765b0ed32f0e25f34d9ccf4237878b9d3f5989a6c3780d1c"
    assert VERSION == "e9b5dea44da18615efc86ff69a5db1422ed6be7178add5c0ad9a35607a0250cb"
