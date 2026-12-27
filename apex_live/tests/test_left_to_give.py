"""How much money is left for another slot: Kalshi's balance less the cash of all slots, or no amount while that is not sure."""

from datetime import timedelta
from decimal import Decimal as D
import re
from threading import Event, enumerate as threads
import time

import httpx
import pytest

from apex_live.exchange import Review
from apex_live.tests.test_desk import BASE, NOW, desk, fill
from apex_live.tests.test_page import browser, order, page, part
from apex_live.tests.test_slot_care import asks
from kalshi_btc_lab.time_utils import utc_iso


def start(desk, n=1, budget="45", **more):
    desk.control("start", slot=n, **dict(dict(recipe="settle", quantity=5, budget=budget), **more))


def finish(desk):
    """Wait for the reading in the background."""
    for thread in threads():
        if thread.name == "balance":
            thread.join(3)
    assert not desk.reading


def look(desk, client=None):
    """What the open page does every five seconds, and what it shows five seconds later."""
    client = client or browser(desk)
    client.get("/?update=1", base_url=BASE)
    finish(desk)
    return client.get("/", base_url=BASE).get_data(as_text=True)


def left(html):
    return re.search(r'<section id="left".*?</section>', html, re.S)[0]


def test_what_is_left_and_how_it_comes_about(desk):
    start(desk)
    start(desk, 2, "30.50")
    desk.control("stop", slot=2)
    html = look(desk)
    assert order(html, "needs", "left", "round-tile", "slot-1")
    section = left(html)
    assert 'data-left="49.50"' in section and "$49.50" in section
    assert "Kalshi balance $125.00 − $75.50 in the slots" in section and "Read " not in section
    assert "Left to give: $49.50" in part(html, "slot-3") and "Left to give" not in part(html, "slot-1") + part(html, "slot-2")


def test_the_three_amounts_always_add_up_and_are_never_too_high(desk):
    start(desk)
    for balance, cash, shown in [("112.4050", "40.1099", ("72.29", "112.40", "40.11")), ("112.4050", "40.1049", ("72.30", "112.40", "40.10")),
                                 ("45.3712", "45.3712", ("0.00", "45.37", "45.37")), ("45.3712", "45.3713", ("-0.01", "45.37", "45.38"))]:
        desk.know(D(balance))
        desk.save(dict(desk.s, cash=cash, basis=cash), None)
        found = desk.view()["left"]
        assert tuple(str(found[k]) for k in ("amount", "balance", "slots")) == shown


def test_a_slot_that_owes_money_gives_none_to_another(desk):
    start(desk)
    desk.control("stop")
    desk.save(dict(desk.s, cash="-0.40", net="-45.40", fees="1", trades=1), None)
    desk.know(D(20))
    assert desk.view()["left"]["amount"] == 20
    start(desk, 2, "20")


def test_the_page_and_the_desk_agree_to_the_cent(desk):
    start(desk)
    start(desk, 2, "30.50")
    amount = desk.view()["left"]["amount"]
    with pytest.raises(Review) as refused:
        start(desk, 3, str(amount + D(".01")))
    assert str(refused.value) == "Only $49.50 is left to give. Choose a smaller budget, or free up another slot’s cash."
    start(desk, 3, str(amount))
    assert desk.view()["left"]["amount"] == 0
    with pytest.raises(Review, match="^Nothing is left to give. Free up another slot’s cash, or add money at Kalshi.$"):
        start(desk, 4, "5")


def test_the_slots_hold_more_than_the_account(desk):
    start(desk)
    desk.client.available, desk.balance = D("40.25"), None
    html = look(desk)
    assert 'data-left="-4.75"' in html and "-$4.75" in left(html) and "Kalshi balance $40.25 − $45.00 in the slots" in left(html)
    assert "The slots hold $4.75 more than your Kalshi account. Nothing is bought until that is fixed." in left(html)
    assert "Left to give: $0.00" in part(html, "slot-3")
    # The top of the page must not say that nothing needs the owner.
    top = part(html, "needs").split('id="left"')[0]
    assert "The slots hold $4.75 more than your Kalshi account." in top
    desk.step()
    assert not desk.client.sent
    top = part(page(desk), "needs").split('id="left"')[0]
    assert top.count("<li>") == 1, "Said once, not for every slot again"
    desk.control("stop")
    with pytest.raises(Review, match="^The slots hold .4.75 more than your Kalshi account. Add money at Kalshi, or free up a slot’s cash.$"):
        desk.control("start")


def skip(desk, *slots):
    """These slots could not buy because the account holds less than all slots together."""
    for n in slots:
        desk.missed(desk.slots[n], "Combined slot cash exceeds available funds. Check balance.", NOW)


def test_a_short_account_is_told_once_for_all_slots(desk):
    for n in (1, 2, 3, 4):
        start(desk, n, "20")
    desk.know(D(70))
    skip(desk, 1, 2, 3, 4)
    assert asks(desk) == ["The slots hold $10.00 more than your Kalshi account. Nothing is bought until that is fixed."]


@pytest.mark.parametrize("late", (1, 400))
def test_a_late_trade_of_one_slot_hides_nothing_about_the_next(desk, late):
    for n in (1, 2, 3):
        start(desk, n, "20")
    desk.step()
    fill(desk, 5, "4.60", ".03")
    desk.know(D(500))
    skip(desk, 2, 3)
    desk.clock = lambda: NOW + timedelta(minutes=10, seconds=late)
    told = asks(desk)
    for n in (2, 3):
        assert f"Slot {n} skipped its last chance. Your Kalshi balance is lower than the cash of all slots together." in told
    assert not any(text.startswith("The slots hold") for text in told)


def test_no_amount_while_an_order_or_a_result_is_open(desk):
    start(desk)
    desk.step()
    assert desk.s["pending"]
    html = look(desk)
    assert desk.view()["left"] is None and 'data-left=""' in html and "still being confirmed" in left(html) and "$" not in left(html)
    assert "Left to give: not known right now" in part(html, "slot-3")
    with pytest.raises(Review) as refused:
        start(desk, 3, "100")
    assert str(refused.value) == "Not enough cash at Kalshi right now. An order or a result is still being confirmed. Try again after that."
    fill(desk, 5, "4.60", ".03")
    desk.client.available = D("120.37")
    assert desk.balance is None and "Checking your Kalshi balance" in left(page(desk))
    assert 'data-left="80.00"' in look(desk), "The money in an open trade is in neither of the two"
    # After the end the payout can be in the balance before it is in the slot.
    desk.clock = lambda: NOW + timedelta(minutes=10)
    desk.client.available = D("125.37")
    html = look(desk)
    assert 'data-left=""' in html and "still being confirmed" in left(html)
    desk.client.expected, desk.client.payout = D(5), D(5)
    desk.step()
    assert 'data-left="80.00"' in look(desk)


def test_the_page_asks_again_only_when_it_has_to(desk):
    asked, clock = [], [NOW]
    desk.clock = lambda: clock[0]
    desk.client.balance = lambda: (asked.append(1), D(125))[1]
    client = browser(desk)
    client.get("/", base_url=BASE)
    client.get("/round?update=1", base_url=BASE)
    assert not asked, "Only the desk's own update asks"
    look(desk, client)
    look(desk, client)
    assert len(asked) == 1
    clock[0] = NOW + timedelta(seconds=59)
    look(desk, client)
    assert len(asked) == 1
    clock[0] = NOW + timedelta(seconds=60)
    look(desk, client)
    assert len(asked) == 2 and desk.balance_at == utc_iso(clock[0])
    desk.balance = None
    look(desk, client)
    assert len(asked) == 3
    desk.client = None
    assert "Connect your Kalshi key" in left(look(desk, client))


def test_a_slow_answer_holds_nothing_up_and_changes_no_version(desk):
    start(desk)
    desk.balance = None
    go, asked = Event(), []

    def slow():
        asked.append(1)
        go.wait(5)
        return D(125)
    desk.client.balance, client = slow, browser(desk)
    version, revs, began = desk.version, [s["rev"] for s in desk.slots.values()], time.monotonic()
    for _ in range(3):
        client.get("/?update=1", base_url=BASE)
    assert desk.lock.acquire(timeout=1) and desk.writer.acquire(timeout=1)
    desk.lock.release(), desk.writer.release()
    assert time.monotonic() - began < 3 and asked == [1], "One at a time"
    go.set()
    finish(desk)
    assert desk.balance == "125" and desk.version == version and [s["rev"] for s in desk.slots.values()] == revs


@pytest.mark.parametrize("change", ["stop", "trade", "key"])
def test_an_answer_from_before_a_change_does_not_count(desk, change):
    start(desk)
    desk.balance = None
    go = Event()
    desk.client.balance = lambda: (go.wait(5), D(999))[1]
    desk.freshen()
    if change == "stop":
        desk.control("stop")
    elif change == "key":
        desk.client = type(desk.client)()
    else:
        desk.save(dict(desk.s, cash="50", net="5", trades=1), None)
    go.set()
    finish(desk)
    assert desk.balance is None and not desk.unread


def test_nobody_asks_while_an_order_is_open(desk):
    start(desk)
    desk.step()
    desk.client.balance = lambda: pytest.fail("It could not be used anyway")
    desk.balance = None
    desk.freshen()
    assert not desk.reading


@pytest.mark.parametrize("trouble", [httpx.ReadTimeout("slow"), Review("The fee rules changed."), KeyError("series"), OSError()], ids=lambda e: type(e).__name__)
def test_when_kalshi_does_not_answer(desk, trouble, monkeypatch):
    start(desk)
    ticks, asked = [1000.0], []
    monkeypatch.setattr("apex_live.desk.time", type("Clock", (), dict(monotonic=staticmethod(lambda: ticks[0]))))

    def fail():
        asked.append(1)
        raise trouble
    desk.client.balance = fail
    desk.clock = lambda: NOW + timedelta(minutes=3)
    html = look(desk)
    # The last answer stays, with its time.
    assert "Kalshi balance $125.00 − $45.00 in the slots" in left(html) and "Read Dec 18, 6:05 PM. Kalshi didn’t answer since." in left(html)
    assert "Check balance" in left(html) and desk.s["running"]
    desk.balance = None
    look(desk)
    assert len(asked) == 1, "It waits a moment before it tries again"
    ticks[0] += 15
    html = look(desk)
    assert len(asked) == 2 and "Your Kalshi balance could not be read." in left(html) and "Check balance" in left(html)
    del desk.client.balance
    desk.control("refresh")
    assert 'data-left="80.00"' in page(desk) and "Read " not in left(page(desk))


def test_the_page_opens_even_when_no_thread_can_start(desk, monkeypatch):
    def full(*args):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr("apex_live.desk.threading.Thread.start", full)
    assert "Stop all trading" in browser(desk).get("/?update=1", base_url=BASE).get_data(as_text=True) and not desk.reading


def test_the_simulation_has_no_such_section(desk, tmp_path):
    assert 'id="left"' not in page(desk, astra_demo=tmp_path)
