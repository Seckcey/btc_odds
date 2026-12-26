"""A slot that cannot buy, or that stopped by itself, says so. What the owner did on purpose is never an alert."""

from datetime import timedelta
from decimal import Decimal as D
import json
from threading import Event, Thread

import httpx
import pytest

from apex_live import astra_watch as watch
from apex_live.desk import Desk
from apex_live.exchange import Review
from apex_live.picks import needs, recipe_picks
from apex_live.recipes import QUIET, most_it_can_cost, shortfall
from apex_live.tests.test_desk import NOW, desk, fill, quote

T = int(NOW.timestamp())


def page(desk):
    from apex_live.tests.test_page import page as opened
    return opened(desk)


def slot(desk, n=1):
    return desk.view()["slots"][n - 1]


def asks(desk, worker=True, alerts=()):
    view = desk.view()
    return [item["text"] for item in needs(view, recipe_picks(view), worker, desk.clock(), alerts)]


def lose_a_trade(desk, budget="45"):
    """25 contracts, and a wrong pick. What is left buys no 25 again."""
    desk.control("start", recipe="settle", quantity=25, budget=budget)
    desk.step()
    fill(desk, 25, "23", ".13")
    desk.client.expected = D(25)
    desk.clock = lambda: NOW + timedelta(minutes=11)
    desk.client.payout = D(0)
    desk.step()
    desk.clock = lambda: NOW
    desk.client.expected, desk.client.payout = D(0), None


def reject(desk, n=1):
    request = httpx.Request("POST", "https://sample.invalid")

    def refuse(payload):
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(400, request=request))
    desk.client.submit = refuse
    desk.control("start", slot=n, recipe="settle", quantity=5, budget="10")
    desk.step()
    assert not desk.slots[n]["running"]


def test_the_cash_that_stopped_a_slot_from_buying():
    short = shortfall("settle", 25, D("20.9034"))
    assert short == dict(have=D("20.9034"), need=D("22.7880"), quantity=25, fits=21)
    assert shortfall("settle", 25, D("22.7880")) is None
    assert shortfall("settle", 25, D("22.7879"))["fits"] == 23
    assert shortfall("settle", 1, D(".50"))["fits"] == 0


@pytest.mark.parametrize("key", list(QUIET))
def test_the_size_it_names_fits_at_every_price(key):
    top = D(str(QUIET[key].entry.max_ask))
    for cash in ("3.33", "20.90", "61.07"):
        fits = shortfall(key, 100, D(cash))["fits"]
        assert most_it_can_cost(top, D(fits)) <= D(cash) < most_it_can_cost(top, D(fits + 1))


@pytest.mark.parametrize("n,low,high", [(1, "0.9212", "0.9710"), (7, "6.3879", "6.7365"), (25, "22.7880", "24.0330"),
                                        (100, "91.1219", "96.1017")])
def test_the_costs_that_the_form_repeats(n, low, high):
    """browser.cjs checks the form against the same numbers."""
    assert [most_it_can_cost(D(p), D(n)) for p in ("0.905", "0.958")] == [D(low), D(high)]


def test_a_recipe_that_buys_a_share_cannot_buy_with_nothing(desk):
    desk.control("start", recipe="gap250_pct100", quantity=50, budget="10")
    state = desk.slots[1]
    desk.save(dict(state, cash="0", net="-10", trades=1), dict(action="Kalshi settled the round", net="-10"))
    assert slot(desk)["short"] == dict(have=D(0), need=None, quantity=None, fits=0, share=D(1))
    assert recipe_picks(desk.view())[1]["cannot"] == "Not enough cash to buy even one contract. This slot has $0.00."
    assert asks(desk) == ["Slot 1 can’t buy. It has $0.00 left."]
    assert watch.inspect_frame(frame(desk), T) == {"cash-1": "Slot 1 can’t buy. Its cash is too low."}
    desk.control("stop")
    desk.control("release")
    with pytest.raises(Review, match="Not enough cash to buy even one contract. This slot has .0.01.$"):
        desk.control("start", recipe="gap250_pct100", quantity=50, budget=".01")


def test_a_share_that_never_pays_for_one_contract_is_refused_and_told(desk):
    """2% of $41.54 is less than one contract costs with fees at 80¢, the lowest price of this recipe."""
    few = "Not enough cash to buy even one contract. This slot has {}. The recipe spends at most 2% of that at a time, so it needs at least $41.55."
    with pytest.raises(Review) as refused:
        desk.control("start", recipe="second_opinion", quantity=100, budget="41.54")
    assert str(refused.value) == few.format("$41.54") and not desk.s["funded"] and not desk.view()["history"]
    desk.control("start", recipe="second_opinion", quantity=100, budget="41.55")
    assert slot(desk)["short"] is None and not asks(desk)
    desk.save(dict(desk.slots[1], cash="40.1099", net="-1.4401", trades=1), dict(action="Kalshi settled the round", net="-1.4401"))
    assert recipe_picks(desk.view())[1]["cannot"] == few.format("$40.10")
    assert asks(desk) == ["Slot 1 can’t buy. It has $40.10 and needs $41.55."]
    assert watch.inspect_frame(frame(desk), T) == {"cash-1": "Slot 1 can’t buy. Its cash is too low."}
    desk.control("stop")
    with pytest.raises(Review, match="at least .41.55"):
        desk.control("start")
    # A recipe that spends twice as much of it can buy.
    desk.control("start", recipe="eight_checks")
    assert desk.s["running"] and slot(desk)["short"] is None and not asks(desk)


def test_a_running_slot_says_it_cannot_buy_whatever_the_price_does(desk):
    lose_a_trade(desk)
    assert desk.s["running"] and D(desk.s["cash"]) == D("21.87")
    desk.statuses[1] = "Watching for an entry."
    assert slot(desk)["short"] == dict(have=D("21.87"), need=D("22.7880"), quantity=25, fits=22)
    assert recipe_picks(desk.view())[1]["cannot"] == (
        "Not enough cash to buy. This slot has $21.87. One buy of 25 contracts costs $22.79 or more.")
    assert asks(desk) == ["Slot 1 can’t buy. It has $21.87 and needs $22.79."]
    desk.control("stop")
    assert slot(desk)["short"] is None and not asks(desk)


def test_a_slot_with_a_trade_or_an_order_is_not_short(desk):
    desk.control("start", recipe="settle", quantity=25, budget="25")
    desk.step()
    assert slot(desk)["pending"] and slot(desk)["short"] is None
    fill(desk, 25, "23", ".13")
    assert slot(desk)["position"] and D(desk.s["cash"]) < 2 and slot(desk)["short"] is None


def test_start_and_resume_refuse_a_size_the_cash_can_never_buy(desk):
    with pytest.raises(Review, match="25 contracts cost .22.79 or more. This slot has .20.00. Choose 20 contracts or fewer"):
        desk.control("start", recipe="settle", quantity=25, budget="20")
    assert not desk.s["funded"] and not desk.view()["history"]
    with pytest.raises(Review, match="too little cash for this recipe"):
        desk.control("start", recipe="settle", quantity=1, budget=".50")
    lose_a_trade(desk)
    desk.control("stop")
    with pytest.raises(Review, match="Choose 22 contracts or fewer"):
        desk.control("start")
    assert not desk.s["running"]
    desk.control("start", quantity=22)
    assert desk.s["running"] and slot(desk)["short"] is None


def test_a_missed_chance_stays_visible_until_the_next_purchase(desk):
    desk.control("cap", cap=D(5))
    desk.control("start", recipe="settle", quantity=10, budget="50")
    desk.step()
    calm = quote()
    calm["features"] = None
    desk.feed.write_text(json.dumps(calm))
    desk.step()
    assert slot(desk)["status"] == "Watching for an entry."
    assert recipe_picks(desk.view())[1]["skipped"] == (
        "Skipped a chance Dec 18 · 6:05:00 PM PST. This purchase would go over the shared limit for this round.")
    assert not asks(desk), "The limit is the owner's own choice"
    desk.control("cap")
    desk.feed.write_text(json.dumps(quote()))
    desk.step()
    fill(desk, 10, "9.20", ".05")
    assert slot(desk)["skipped"] is None


def test_too_little_cash_at_the_price_of_the_moment_needs_the_owner(desk):
    desk.control("start", recipe="settle", quantity=10, budget="9.20")
    assert slot(desk)["short"] is None
    desk.feed.write_text(json.dumps(quote() | {"bids": {"yes": [[".94", "500"]], "no": [[".055", "250"]]},
                                              "features": quote()["features"] | {"max_yes_bid": .94, "max_no_bid": .055}}))
    desk.step()
    assert not desk.client.sent and slot(desk)["skipped"]["reason"] == "Not enough slot cash for this size."
    assert asks(desk) == ["Slot 1 skipped its last chance. It didn’t have enough cash."]


def test_a_slot_that_stopped_itself_says_why_until_the_owner_acts(desk):
    reject(desk)
    assert slot(desk)["halted"]["action"] == "Order rejected. Stopped."
    assert asks(desk) == ["Slot 1 stopped itself. Kalshi didn’t accept an order (400)."]
    for _ in range(70):
        desk.save(desk.slots[2], dict(action="Checking fills"))
    assert "Order rejected" not in json.dumps(desk.view()["history"]) and asks(desk)
    again = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        assert asks(again)
        again.control("stop")
        assert slot(again)["halted"] is None and not asks(again)
    finally:
        again.db.close()


def test_what_the_owner_stopped_is_not_a_problem(desk):
    desk.control("start", slot=3, recipe="settle", quantity=5, budget="10")
    desk.control("stop", slot=3)
    assert slot(desk, 3)["halted"] is None and not asks(desk)
    # A pending order can still be settled after the stop. That is not a new stop.
    desk.save(desk.slots[3], dict(action="Verified no purchase after settlement. Stopped."))
    assert slot(desk, 3)["halted"] is None


def test_the_last_purchase_is_remembered_after_a_restart(desk):
    assert slot(desk)["bought"] is None
    lose_a_trade(desk)
    again = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        assert slot(again)["bought"] == slot(desk)["bought"] == desk.view()["history"][-3]["time"]
    finally:
        again.db.close()


def test_the_list_of_needs(desk):
    assert asks(desk, worker=False) == ["The order worker isn’t responding. Check your Kalshi portfolio."]
    assert asks(desk, alerts=["Prices are missing."]) == ["Prices are missing."]
    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.step()
    assert not asks(desk)
    desk.clock = lambda: NOW + timedelta(seconds=61)
    assert asks(desk) == ["Slot 1 is waiting for Kalshi to confirm an order. Don’t repeat it."]


def frame(desk, now=T):
    return watch.project(desk.view(), {}, True, now)


def test_watch_alerts_only_on_what_the_owner_did_not_do(desk):
    desk.control("start", slot=3, recipe="settle", quantity=5, budget="10")
    desk.control("cap", cap=D("8.00"))
    first = watch.update(frame(desk), T)
    assert not first["active"] and not first["notices"]
    desk.control("cap")
    desk.control("stop", slot=3)
    second = watch.update(frame(desk, T + 1), T + 1, first)
    assert not second["active"]
    assert [n["text"] for n in second["notices"]] == ["The round limit changed from $8.00 to no limit."]
    # The note comes once, also after an outage.
    away = watch.update(None, T + 20, second)
    back = watch.update(frame(desk, T + 21), T + 21, away)
    assert sum("round limit" in n["text"] for n in back["notices"]) == 1


def test_watch_covers_every_slot_that_stops_itself_or_cannot_buy(desk):
    reject(desk, 3)
    del desk.client.submit
    lose_a_trade(desk)
    assert watch.inspect_frame(frame(desk), T) == {
        "stop-3": "Slot 3 stopped itself. Recent activity shows why.",
        "cash-1": "Slot 1 can’t buy. Its cash is too low.",
    }


def test_alerts_of_the_old_settings_file_clear_by_themselves(desk):
    old = dict(active={"limit": "The shared purchase limit changed.", "stop-2": "Slot 2 is stopped."}, notices=[],
               seen=dict(peak="5"), gap=None, first_wait=None)
    report = watch.update(frame(desk), T, old)
    assert not report["active"] and [n["kind"] for n in report["notices"]] == ["clear"]


def test_watch_still_misses_a_slot_the_desk_leaves_out(desk):
    view = desk.view()
    del view["slots"][1]
    assert set(watch.inspect_frame(watch.project(view, {}, True, T), T)) == {"missing-2"}


def test_keeping_a_slot_stopped_never_stops_a_slot_that_runs_again(desk):
    reject(desk)
    old = desk.s["rev"]
    desk.control("start", quantity=5)
    with pytest.raises(Review, match="This slot changed"):
        desk.control("keep_stopped", revision=old)
    with pytest.raises(Review, match="This slot changed"):
        desk.control("keep_stopped")
    assert desk.s["running"]


@pytest.mark.parametrize("busy,call", [("buying", "balance"), ("selling", "check_position"), ("settling", "settlement")])
def test_keeping_a_slot_stopped_waits_for_the_trade_of_another_one(desk, busy, call):
    reject(desk)
    del desk.client.submit
    desk.control("start", slot=2, recipe="no_stop", quantity=10, budget="20")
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
    answer = Thread(target=lambda: desk.control("keep_stopped", slot=1, revision=desk.slots[1]["rev"]))
    answer.start()
    answer.join(.3)
    go.set()
    worker.join(3)
    answer.join(3)
    assert desk.halted[1] is None
    if busy == "settling":
        assert not desk.slots[2]["position"] and desk.slots[2]["wins"] == 1
    else:
        assert len(desk.client.sent) == sent + 1 and desk.slots[2]["pending"]


def test_freeing_the_cash_settles_a_self_stop_for_good(desk):
    """The card shows the reason right above that button. An alert about an empty slot would never clear."""
    reject(desk)
    desk.control("release")
    assert slot(desk)["halted"] is None and not asks(desk)
    again = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        assert slot(again)["halted"] is None
    finally:
        again.db.close()


def test_a_stop_of_all_slots_covers_each_of_them(desk):
    for n in (1, 2):
        desk.control("start", slot=n, recipe="settle", quantity=5, budget="10")
    desk.control("stop_all")
    for n in (1, 2):
        desk.save(desk.slots[n], dict(action="Verified no purchase after settlement. Stopped."))
    assert not asks(desk)


def reopened(desk, *rows):
    """The desk after a restart, with these rows at the end of its history."""
    with desk.db:
        desk.db.executemany("INSERT INTO history(body) VALUES(?)", [(r if isinstance(r, str) else json.dumps(r),) for r in rows])
    return Desk(desk.home, desk.feed, desk.client, lambda: NOW)


def test_rows_of_the_first_version_belong_to_slot_one(desk):
    again = reopened(desk, dict(action="Bought", time="2026-12-18T20:00:00Z"), dict(action="Stopped for review", reason="Old."))
    try:
        assert slot(again)["bought"] == "2026-12-18T20:00:00Z" and slot(again)["halted"]["reason"] == "Old."
        assert not slot(again, 2)["bought"]
    finally:
        again.db.close()


def test_a_damaged_row_costs_the_page_a_note_and_never_the_desk(desk):
    again = reopened(desk, dict(action="Bought"), dict(action="Stopped", slot=[1]), dict(action="Bought", time="broken", slot=9),
                     dict(action="Bought", time="2026-12-18T20:00:00Z"))
    try:
        assert slot(again)["bought"] == "2026-12-18T20:00:00Z"
        again.control("start", recipe="settle", quantity=5, budget="10")
        version = again.version
        again.remember = lambda row: 1 / 0
        again.control("stop")
        assert again.version == version + 1 and not again.s["running"], "A note that fails changes nothing else"
    finally:
        again.db.close()


def test_an_unreadable_row_is_passed_over(desk):
    again = reopened(desk, "{broken", dict(action="Bought", time="2026-12-18T20:00:00Z"))
    try:
        assert again.bought[1] == "2026-12-18T20:00:00Z"
        again.control("start", recipe="settle", quantity=5, budget="10")
        html = page(again)
        assert "Stop all trading" in html and "Stop slot 1" in html and "This entry can’t be read" in html
    finally:
        again.db.close()


def test_a_change_that_is_rolled_back_leaves_no_note(desk):
    desk.control("start", recipe="settle", quantity=5, budget="10")
    broken = dict(desk.slots[2], cash="1")
    with pytest.raises(Review):
        desk.commit([(dict(desk.s, running=False), dict(action="Stopped for review", reason="x")), (broken, None)])
    assert desk.s["running"] and desk.halted[1] is None and desk.asked[1] == "Started"
    assert desk.db.execute("SELECT count(*) FROM history").fetchone()[0] == 1


def test_nothing_private_reaches_watch_or_the_popout(desk, tmp_path):
    from apex_live.astra_publisher import write_update
    from apex_live.astra_recorder import Recorder
    from apex_live.tests.test_desk import BASE
    from apex_live.tests.test_page import browser
    reject(desk)
    desk.halted[1] = dict(desk.halted[1], order_id="PRIVATE", reason="PRIVATE")
    desk.skipped[1] = dict(at="2026-12-19T02:00:00Z", reason="PRIVATE")
    folder = tmp_path / "out"
    folder.mkdir()
    write_update(folder, Recorder(folder), desk.view(), {}, True, T)
    assert list(folder.glob("*.json")) and all("PRIVATE" not in f.read_text() for f in folder.glob("*.json"))
    desk.control("start", slot=2, recipe="settle", quantity=5, budget="10")
    desk.skipped[2] = desk.skipped[1]
    for action in ("Order rejected. Stopped.", "Stopped for review"):
        desk.halted[1]["action"] = action
        popup = browser(desk).get("/round", base_url=BASE).get_data(as_text=True)
        assert "This slot stopped itself" in popup and "Skipped a chance" in popup and "PRIVATE" not in popup
