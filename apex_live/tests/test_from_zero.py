"""A card counts from the start of its recipe, or from where the owner set it to zero. The totals behind it never change."""

from datetime import timedelta
from decimal import Decimal as D
import json
import re
from threading import Event, Thread

import pytest

from apex_live import astra_ask as ask, astra_watch as watch
from apex_live.astra_publisher import write_update
from apex_live.astra_recorder import Recorder
from apex_live.desk import Desk
from apex_live.exchange import Review
from apex_live.tests import test_cheap_leaders as cheap, test_five_minute as five
from apex_live.tests.test_desk import BASE, NOW, desk, fill, quote
from apex_live.tests.test_page import browser, page, part
from apex_live.tests.test_slot_care import frame, lose_a_trade, slot
from kalshi_btc_lab.time_utils import utc_iso

TOTALS = ("net", "fees", "trades", "wins", "basis", "cash", "budget", "results")
WAIT = "Wait until this trade is finished. Then set the results to zero."


def count(desk, n=1):
    return slot(desk, n)["count"]


def shown(desk, n=1):
    """What the card counts: profit, finished trades, wins, fees."""
    c = count(desk, n)
    return D(c["net"]), c["trades"], c["wins"], D(c["fees"])


def adds_up(desk, n=1):
    s, c = slot(desk, n), count(desk, n)
    return c["cash"] + c["net"] == s["available"] + s["exposure"] + s["reserved"]


def zero(desk, n=1):
    desk.control("zero", slot=n, revision=desk.slots[n]["rev"])


def win_a_trade(desk, n=1):
    """The slot buys five, holds them and is paid."""
    desk.step()
    fill(desk, 5, "4.60", ".03")
    assert adds_up(desk, n)
    desk.client.expected, desk.client.payout = D(5), D(5)
    desk.clock = lambda: NOW + timedelta(minutes=11)
    desk.step()
    desk.clock = lambda: NOW
    desk.client.expected, desk.client.payout = D(0), None


def test_another_recipe_starts_from_zero_and_the_totals_stay(desk):
    lose_a_trade(desk)
    assert shown(desk) == (D("-23.13"), 1, 0, D(".13")) and adds_up(desk)
    desk.control("stop")
    before = {k: desk.s[k] for k in TOTALS}
    desk.control("start", recipe="hold", quantity=5)
    assert shown(desk) == (0, 0, 0, 0) and adds_up(desk)
    assert count(desk)["cash"] == D("21.87") and count(desk)["since"] == utc_iso(NOW)
    assert count(desk)["before"] == dict(net=D("-23.13"), trades=1, wins=0)
    after = {k: desk.s[k] for k in TOTALS}
    assert after.pop("results") == {**before.pop("results"), "hold": dict(net="0.00", fees="0.00", trades=0, wins=0)}
    assert after == before and desk.view()["totals"]["net"] == D("-23.13")


def test_the_same_recipe_goes_on_counting_after_a_stop(desk):
    lose_a_trade(desk)
    mark = desk.s["mark"]
    desk.control("stop")
    desk.control("start", quantity=5)
    assert desk.s["mark"] == mark and shown(desk) == (D("-23.13"), 1, 0, D(".13"))


def test_new_cash_starts_from_zero_with_the_same_recipe_too(desk):
    lose_a_trade(desk)
    desk.control("stop")
    desk.control("release")
    assert shown(desk) == (D("-23.13"), 1, 0, D(".13")), "Freeing the cash hides no result"
    assert "Counting since Dec 18, 6:05 PM.<" in part(page(desk), "slot-1")
    desk.control("start", quantity=5, budget="30")
    assert shown(desk) == (0, 0, 0, 0) and count(desk)["cash"] == 30 and adds_up(desk)


@pytest.mark.parametrize("running", (True, False))
def test_the_owner_sets_a_slot_to_zero(desk, running):
    desk.control("start", recipe="settle", quantity=5, budget="50")
    win_a_trade(desk)
    if not running:
        desk.control("stop")
    old, notes = dict(desk.s), [dict(n) for n in (desk.asked, desk.halted, desk.bought, desk.skipped, desk.statuses, desk.ready, desk.due)]
    zero(desk)
    assert shown(desk) == (0, 0, 0, 0) and adds_up(desk)
    assert count(desk)["before"] == dict(net=D(".37"), trades=1, wins=1)
    changed = {k for k in old if old[k] != desk.s[k]}
    assert changed == {"mark", "rev"} and desk.s["rev"] == old["rev"] + 1
    assert notes == [dict(n) for n in (desk.asked, desk.halted, desk.bought, desk.skipped, desk.statuses, desk.ready, desk.due)]
    rows = desk.view()["history"]
    assert [r["action"] for r in rows].count("Results set to zero") == 1 and rows[0]["action"] == "Results set to zero"
    # The next trade counts from here.
    desk.save(dict(desk.s, last_market=None), None)
    desk.client._remaining_fills = lambda *a: []
    if running:
        win_a_trade(desk)
        assert shown(desk) == (D(".37"), 1, 1, D(".03")) and adds_up(desk) and D(desk.s["net"]) == D(".74")


def test_a_self_stop_stays_a_self_stop(desk):
    from apex_live.tests.test_slot_care import reject
    reject(desk)
    zero(desk)
    assert desk.halted[1]["action"] == "Order rejected. Stopped." and not desk.s["running"]


def test_not_during_a_trade_and_not_from_an_old_page(desk):
    desk.control("start", recipe="settle", quantity=5, budget="50")
    old = desk.s["rev"]
    desk.step()
    assert desk.s["pending"]
    with pytest.raises(Review) as refused:
        zero(desk)
    assert str(refused.value) == WAIT
    fill(desk, 5, "4.60", ".03")
    assert desk.s["position"]
    state = desk.s
    with pytest.raises(Review) as refused:
        zero(desk)
    assert str(refused.value) == WAIT and desk.s is state
    with pytest.raises(Review, match="This slot changed"):
        desk.control("zero", revision=old)


@pytest.mark.parametrize("busy,call", [("buying", "balance"), ("selling", "check_position"), ("settling", "settlement")])
def test_setting_to_zero_never_throws_away_the_order_of_another_slot(desk, busy, call):
    lose_a_trade(desk)
    desk.control("stop")
    desk.control("start", slot=2, recipe="no_stop", quantity=10, budget="20")
    # An earlier trade of this round is over, so the desk checks the round as a whole. That is not what is tested here.
    desk.client._remaining_fills = lambda *a: []
    if busy != "buying":
        desk.step()
        fill(desk, 10, "9.20", ".05")
        desk.client.expected = D(10)
    if busy == "selling":
        desk.feed.write_text(json.dumps(quote(bid=".97")))
    if busy == "settling":
        desk.clock, desk.client.payout = (lambda: NOW + timedelta(minutes=11)), D(10)
    asked, go, real, sent = Event(), Event(), getattr(desk.client, call), len(desk.client.sent)

    def slow(*args):
        asked.set()
        go.wait(3)
        return real(*args)

    setattr(desk.client, call, slow)
    worker = Thread(target=desk.step)
    worker.start()
    assert asked.wait(2)
    answer = Thread(target=zero, args=(desk,))
    answer.start()
    answer.join(.3)
    assert answer.is_alive() and count(desk)["trades"] == 1, "It waits for the order"
    go.set()
    worker.join(3)
    answer.join(3)
    assert count(desk)["trades"] == 0
    if busy == "settling":
        assert not desk.slots[2]["position"] and desk.slots[2]["wins"] == 1
    else:
        assert len(desk.client.sent) == sent + 1 and desk.slots[2]["pending"]


def test_a_purchase_that_came_first_is_seen(desk):
    """The page showed no trade. While the click waited, this very slot bought."""
    desk.control("start", recipe="settle", quantity=5, budget="50")
    asked, go, real, failed = Event(), Event(), desk.client.balance, []
    desk.client.balance = lambda: (asked.set(), go.wait(3), real())[2]
    worker = Thread(target=desk.step)
    worker.start()
    assert asked.wait(2)

    def click():
        try:
            desk.control("zero")
        except Review as exc:
            failed.append(str(exc))
    answer = Thread(target=click)
    answer.start()
    go.set()
    worker.join(3)
    answer.join(3)
    assert failed == [WAIT] and desk.s["pending"] and len(desk.client.sent) == 1


def test_a_slot_that_bought_and_sold_in_this_round_still_waits_for_the_next(desk):
    desk.control("start", recipe="no_stop", quantity=10, budget="20")
    desk.step()
    fill(desk, 10, "9.20", ".05")
    desk.client.expected = D(10)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.step()
    fill(desk, 10, "9.70", ".02")
    desk.client.expected = D(0)
    desk.feed.write_text(json.dumps(quote()))
    zero(desk)
    desk.step()
    assert len(desk.client.sent) == 2 and desk.statuses[1] == "This round is done. Waiting for the next one."


def test_a_five_minute_slot_still_buys_at_its_moment(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(five.after(-60, five=None)))
    from apex_live.tests.test_desk import Fake
    desk = Desk(tmp_path, path, Fake(), lambda: five.CUTOFF - timedelta(seconds=60))
    try:
        five.start(desk)
        five.at(desk, 1)
        zero(desk)
        desk.step()
        assert len(desk.client.sent) == 1 and desk.s["pending"]
    finally:
        desk.db.close()


def test_a_cheap_leader_keeps_its_minutes(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(quote(cheap.mark(0, 5))))
    from apex_live.tests.test_desk import Fake
    desk = Desk(tmp_path, path, Fake(), lambda: cheap.mark(0, 5))
    desk.client.available = D(5000)
    try:
        cheap.start(desk, key="yardstick")
        cheap.at(desk, 3)
        desk.step()
        fill(desk, 0, 0, 0)
        zero(desk)
        cheap.at(desk, 3, 3)
        desk.step()
        assert len(desk.client.sent) == 1 and desk.statuses[1] == cheap.NOTES["used"]
        cheap.at(desk, 4)
        zero(desk)
        desk.step()
        assert len(desk.client.sent) == 2
    finally:
        desk.db.close()


def without_mark(desk):
    """The desk after the update: rows that the version before it wrote."""
    for i, s in desk.slots.items():
        body = {k: v for k, v in s.items() if k != "mark"}
        with desk.db:
            desk.db.execute("INSERT OR REPLACE INTO account VALUES(?,?)", (i, json.dumps(body)))
    return Desk(desk.home, desk.feed, desk.client, lambda: NOW)


def test_the_update_alone_shows_only_the_recipe_of_now(desk):
    lose_a_trade(desk)
    desk.control("stop")
    desk.control("start", recipe="hold", quantity=5)
    again = without_mark(desk)
    try:
        assert shown(again) == (0, 0, 0, 0) and count(again)["since"] is None
        assert count(again)["before"] == dict(net=D("-23.13"), trades=1, wins=0)
        card = part(page(again), "slot-1")
        assert "This recipe so far." in card and "Before that: -$23.13 after fees · 0 of 1 won." in card
        assert re.search(r'Profit after fees<b class="">\$0\.00', card) and re.search(r"Finished trades<b>0<", card)
        again.control("stop")
        again.control("start")
        assert again.s["mark"] is None, "Resuming the same recipe starts no new count"
    finally:
        again.db.close()


@pytest.mark.parametrize("damage", [dict(recipe="hold"), dict(cash="1"), dict(net="x"), dict(trades=None), "x", dict(cash=None)], ids=str)
def test_a_mark_that_does_not_fit_is_left_aside(desk, damage):
    """An older version that ran in between keeps the mark and does not move it. Then the recipe's own results count."""
    lose_a_trade(desk)
    desk.control("stop")
    desk.save(dict(desk.s, mark=damage if damage == "x" else dict(desk.s["mark"], **damage)), None)
    assert shown(desk) == (D("-23.13"), 1, 0, D(".13")) and count(desk)["since"] is None
    assert "Stop all trading" in page(desk) and "This recipe so far." in part(page(desk), "slot-1")


def test_the_mark_survives_a_restart(desk):
    lose_a_trade(desk)
    zero(desk)
    again = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        assert shown(again) == (0, 0, 0, 0) and count(again) == count(desk) and again.asked == desk.asked
    finally:
        again.db.close()


def test_the_card_and_the_button(desk):
    assert "Set results to zero" not in page(desk) and "so far" not in part(page(desk), "slot-1"), "An unused slot has nothing to count"
    lose_a_trade(desk)
    client = browser(desk)
    card = part(client.get("/", base_url=BASE).get_data(as_text=True), "slot-1")
    assert "Counting since Dec 18, 6:05 PM, from $45.00." in card and "Before that" not in card and "Set results to zero" in card
    form = dict(csrf="token", action="zero", slot="1")
    assert client.post("/", base_url=BASE, headers={"Origin": BASE}, data=form).status_code == 400, "It names the version of the page"
    client.post("/", base_url=BASE, headers={"Origin": BASE}, data=dict(form, rev=desk.s["rev"]))
    html = client.get("/", base_url=BASE).get_data(as_text=True)
    card = part(html, "slot-1")
    assert "from $21.87." in card and "Before that: -$23.13 after fees · 0 of 1 won." in card and "Set results to zero" not in card
    assert re.search(r"Win rate<b>—<", card) and re.search(r"Fees<b>\$0\.00<", card)
    # The whole desk still shows everything, and says so.
    assert re.search(r'Profit after fees, all time<b class="negative">-\$23\.13', html) and re.search(r"Fees, all time<b>\$0\.13", html)
    all_time = "This recipe in this slot, all time: -$23.13 after fees · 0 of 1 won"
    assert all_time not in card, "The line above says it already"
    # Back to a recipe after another one, both have a part in what was before.
    desk.slots[1] = dict(desk.s, trades=2, mark=dict(desk.s["mark"], trades=2), results=dict(desk.s["results"], hold=dict(net="0", fees="0", trades=1, wins=0)))
    card = part(page(desk), "slot-1")
    assert "Before that: -$23.13 after fees · 0 of 2 won." in card and all_time in card


def test_the_assistant_says_the_same_as_the_card(desk):
    lose_a_trade(desk)
    zero(desk)
    now = int(NOW.timestamp())
    seen = watch.update(frame(desk), now)
    row = seen["frame"]["slots"][0]
    assert (D(row["net"]), row["trades"], row["wins"], D(row["fees"])) == shown(desk) and row["since"] == now
    text = ask.explain(seen, "results", 1, now)
    assert text.startswith("Slot 1 won 0 of 0 finished trades. Net after fees is $0.00. Counting since Dec 18 at 06:05 PM PST.")
    assert "Before that it won 0 of 1. Net after fees was -$23.13." in text
    assert "has paid $0.00 in fees" in ask.explain(seen, "fees", 1, now) and "Counting since Dec 18" in ask.explain(seen, "fees", 1, now)
    # All slots together: everything, and it says so.
    assert "won 0 of 1 finished trades, all time. Net after fees is -$23.13." in ask.explain(seen, "results", 0, now)
    assert "has paid $0.13 in fees, all time" in ask.explain(seen, "fees", 0, now)
    again = without_mark(desk)
    try:
        seen = watch.update(frame(again), now)
        assert "Net after fees is -$23.13. This is its current recipe so far." in ask.explain(seen, "results", 1, now)
    finally:
        again.db.close()


def test_the_round_comparison_keeps_the_raw_totals(desk, tmp_path):
    lose_a_trade(desk)
    folder, now = tmp_path / "out", int(NOW.timestamp())
    folder.mkdir()
    market = dict(now=now * 1000, market=dict(open=(now - 300) * 1000, close=(now + 600) * 1000, ticker="SAMPLE", target=97000))
    recorder = Recorder(folder)
    write_update(folder, recorder, desk.view(), market, True, now)
    before = recorder.active["last"]
    zero(desk)
    write_update(folder, recorder, desk.view(), market, True, now + 1)
    assert recorder.active["last"] == before and before["1"]["net"] == "-23.13" and before["1"]["trades"] == 1
