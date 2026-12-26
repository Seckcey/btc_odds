"""The desk's page: what comes first, and what it says about each slot."""

from datetime import timedelta
from decimal import Decimal as D
import re

import pytest

from apex_live.desk import Desk
from apex_live.recipes import VALUE, least_cash
from apex_live.astra_panel import panel
from apex_live.astra_watch import atomic_json, project, update
from apex_live.tests.test_desk import BASE, NOW, desk, fill
from apex_live.tests.test_slot_care import lose_a_trade, reject
from apex_live.web import create_app


def browser(desk, **more):
    client = create_app(desk, **more).test_client()
    with client.session_transaction(base_url=BASE) as session:
        session.update(owner=True, csrf="token")
    return client


def page(desk, **more):
    return browser(desk, **more).get("/", base_url=BASE).get_data(as_text=True)


def part(html, name):
    """One element with an id, up to the next section or element with an id that is refreshed."""
    return re.split(r"<section|<nav|<div id=\"(?:round-picks|overview)", html[html.index(f'id="{name}"'):], maxsplit=1)[0]


def order(html, *names):
    found = [html.index(f'id="{name}"') for name in names]
    return found == sorted(found)


def test_what_needs_the_owner_comes_first_and_slots_before_the_account(desk, tmp_path):
    assert order(page(desk, astra_root=tmp_path), "needs", "round-tile", "slot-1", "slot-4", "account", "astra", "activity")
    desk.client = None
    assert order(page(desk), "needs", "round-tile", "account", "slot-1", "activity"), "Without a key, connecting comes first"


def test_the_top_says_when_nothing_is_wrong(desk):
    assert "Nothing needs you. No slot is running." in part(page(desk), "needs")
    assert "Trading stopped" not in part(page(desk), "slot-1"), "The pill says it already"
    desk.control("start", recipe="settle", quantity=5, budget="10")
    assert "Nothing needs you. 1 of 4 slots is running." in part(page(desk), "needs")


def test_the_top_says_when_kalshi_is_not_connected(desk):
    desk.client = None
    top = part(page(desk), "needs")
    assert "Kalshi isn’t connected" in top and "Nothing needs you" not in top


def test_a_slot_that_cannot_buy_looks_different_everywhere(desk):
    lose_a_trade(desk)
    html = page(desk)
    top, card = part(html, "needs"), part(html, "slot-1")
    assert 'href="#slot-1"' in top and "Slot 1 can’t buy. It has $21.87 and needs $22.79." in top
    assert 'class="pill stuck">Can’t buy<' in card and "Running" not in card
    assert "Not enough cash to buy. This slot has $21.87. One buy of 25 contracts costs $22.79 or more." in card
    assert "set contracts per buy to 22 or fewer" in card and "Stop slot 1" in card
    assert "Not enough cash to buy" in part(html, "round-picks") and "1 of 4 running · 1 can’t buy" in html


def test_a_share_that_is_too_small_looks_the_same_and_the_form_knows_it(desk):
    desk.control("start", recipe="second_opinion", quantity=100, budget="50")
    assert "Can’t buy" not in part(page(desk), "slot-1")
    desk.save(dict(desk.slots[1], cash="40", net="-10", trades=1), dict(action="Kalshi settled the round", net="-10"))
    html = page(desk)
    card = part(html, "slot-1")
    assert "Slot 1 can’t buy. It has $40.00 and needs $41.55." in part(html, "needs") and 'class="pill stuck">Can’t buy<' in card
    assert "at most 2% of that at a time, so it needs at least $41.55." in card
    assert "stop this slot, then choose another recipe and resume. Or free up its cash and start it with a bigger budget." in card
    needed = dict(re.findall(r'<option value="(\w+)"[^>]* data-need="([^"]+)"', part(html, "slot-2")))
    assert {key: D(cash) for key, cash in needed.items()} == {key: least_cash(key) for key in VALUE}


def test_a_slot_that_stopped_itself_can_be_left_stopped(desk):
    reject(desk)
    client = browser(desk)
    card = part(client.get("/", base_url=BASE).get_data(as_text=True), "slot-1")
    assert "Stopped itself" in card and "Kalshi didn’t accept an order (400)." in card and "Keep it stopped" in card
    client.post("/", base_url=BASE, headers={"Origin": BASE}, data=dict(csrf="token", action="keep_stopped", slot="1", rev=desk.s["rev"]))
    html = client.get("/", base_url=BASE).get_data(as_text=True)
    assert "Nothing needs you" in html and "Keep it stopped" not in html and "Stopped itself" not in html


def test_a_card_tells_its_state_once(desk):
    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.control("start", slot=2, recipe="settle", quantity=5, budget="10")
    desk.control("stop", slot=2)
    html = page(desk)
    running, stopped = part(html, "slot-1"), part(html, "slot-2")
    assert running.count("Waiting for a price that fits this recipe.") == 1 and 'class="pick"' not in running + stopped
    assert 'class="pill ">Stopped<' in stopped and "Trading is stopped" not in stopped
    desk.step()
    assert "No purchase confirmed yet" in part(page(desk), "slot-1")


def test_an_empty_slot_suggests_no_budget_and_cash_is_never_rounded_up(desk):
    budget = re.search(r'<input name="budget"[^>]*>', part(page(desk), "slot-1"))[0]
    assert 'value=""' in budget and "required" in budget
    desk.control("start", recipe="settle", quantity=5, budget="50")
    desk.step()
    fill(desk, 5, "4.60", ".0288")
    desk.client.expected, desk.client.payout = D(5), D(5)
    desk.clock = lambda: NOW.replace(minute=16)
    desk.step()
    desk.control("stop")
    budget = re.search(r'<input name="budget"[^>]*>', part(page(desk), "slot-1"))[0]
    assert desk.s["cash"] == "50.3712" and 'value="50.37"' in budget and 'data-cash="50.3712"' in budget


def test_money_made_has_a_sign_and_zero_has_no_colour(desk):
    assert re.search(r'Profit after fees<b class="">\$0\.00', part(page(desk), "slot-1"))
    lose_a_trade(desk)
    card = part(page(desk), "slot-1")
    assert re.search(r'Profit after fees<b class="negative">-\$23\.13', card)
    assert "Last bought Dec 18 · 6:05:00 PM PST" in card
    row = re.search(r"<tr><td>Dec 18 · 6:16:00 PM PST</td>.*?</tr>", part(page(desk), "activity"))[0]
    assert '<td class="negative">-$23.13</td>' in row


def test_activity_is_in_pacific_time_with_the_result_early(desk):
    desk.control("cap")
    html = part(page(desk), "activity")
    assert re.findall(r"<th>(.*?)</th>", html)[:4] == ["Time", "Slot", "Activity", "Net"]
    assert "Pacific time" in html and "UTC" not in html and "No limit" in html


def test_a_purchase_days_ago_says_how_long(desk):
    from apex_live.picks import ago
    assert ago(None, NOW) == "No purchase yet."
    assert ago("broken", NOW) == "The time of its last purchase is unavailable."
    assert ago("2026-12-19T02:05:00Z", NOW + timedelta(hours=30)) == "Last bought Dec 18 · 6:05:00 PM PST, 1 day ago."
    assert ago("2026-12-19T02:05:00Z", NOW + timedelta(days=4)) == "Last bought Dec 18 · 6:05:00 PM PST, 4 days ago."


@pytest.mark.parametrize("active,text", [({"prices": "No prices for a minute."}, "No prices for a minute."),
                                         ({"cash-1": "Doubled."}, "Nothing needs you")])
def test_the_top_adds_only_what_watch_alone_can_see(desk, tmp_path, active, text):
    import time
    now = int(time.time())
    for name in ("watch",):
        (tmp_path / name).mkdir()
    report = update(None, now)
    report["active"] = active
    atomic_json(tmp_path / "watch/report.json", report)
    top = part(page(desk, astra_root=tmp_path), "needs")
    assert text in top and "Doubled" not in top


def test_a_silent_watch_is_worth_a_line(desk, tmp_path):
    assert "Astra Watch isn’t reporting" in part(page(desk, astra_root=tmp_path), "needs")


def test_an_open_trade_says_once_what_it_waits_for(desk):
    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.step()
    fill(desk, 5, "4.60", ".0288")
    desk.client.expected = D(5)
    desk.step()
    assert desk.statuses[1] == "Holding to settlement."
    card = part(page(desk), "slot-1")
    assert "This recipe waits for the final result." in card and "Holding to settlement" not in card
    desk.statuses[1] = "Connection interrupted. Waiting for Kalshi."
    assert "Connection interrupted" in part(page(desk), "slot-1")


def test_a_stop_of_the_owner_is_no_warning(desk):
    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.control("stop")
    assert '<div class="pick-detail">Trading is stopped.</div>' in part(page(desk), "round-picks")
    reject(desk, 3)
    assert '<div class="pick-caution">This slot stopped itself.' in part(page(desk), "round-picks")


def test_watch_shows_cents_like_the_rest_of_the_page(desk):
    desk.control("start", recipe="settle", quantity=25, budget="45")
    desk.step()
    fill(desk, 25, "23", ".1235")
    desk.client.expected, desk.client.payout = D(25), D(0)
    desk.clock = lambda: NOW + timedelta(minutes=11)
    desk.step()
    assert desk.s["cash"] == "21.8765"
    summary = panel(update(project(desk.view(), {}, True, int(NOW.timestamp())), int(NOW.timestamp())))["summary"]
    assert (summary["cash"], summary["net"], summary["risk"]) == ("$21.87", "-$23.12", "$0.00")


@pytest.mark.parametrize("damage", ["broken", None, "gone", ["2026"], "0001-01-01T00:00:00Z"])
def test_damaged_times_never_take_the_stop_buttons_away(desk, damage):
    def spoil(trade, *names):
        for name in names:
            trade.pop(name) if damage == "gone" else trade.update({name: damage})

    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.control("start", slot=2, recipe="settle", quantity=5, budget="10")
    desk.step()
    spoil(desk.slots[1]["pending"], "at")
    desk.bought[1] = damage
    html = page(desk)
    assert "Stop all trading" in html and "Stop slot 1" in html and "Stop slot 2" in html
    assert "Slot 1 is waiting for Kalshi to confirm an order" in part(html, "needs")
    desk.slots[1]["pending"]["at"] = "2026-12-19T02:05:00Z"
    fill(desk, 5, "4.60", ".0288")
    spoil(desk.slots[1]["position"], "at", "close")
    html = page(desk)
    assert "Stop all trading" in html and "Stop slot 1" in html
    assert re.search("Slot 1 (could not be verified|is still waiting for a result)", part(html, "needs"))
    assert browser(desk).get("/round", base_url=BASE).status_code == 200


SHOWN = ("time", "slot", "action", "code", "amount", "reason", "limit", "side", "net", "qty", "recipe", "fees", "gross", "ticker")


@pytest.mark.parametrize("odd", [["yes"], {"a": 1}, None, "x", -1, 1e999, True, "0001-01-01T00:00:00Z"], ids=str)
@pytest.mark.parametrize("action", ["Bought", "Settled", "Stopped for review"])
def test_no_value_in_the_history_takes_the_stop_buttons_away(desk, action, odd):
    from apex_live.tests.test_slot_care import reopened
    good = dict(time="2026-12-19T02:00:00Z", slot=1, action=action, side="yes", net="1", qty="5", recipe="settle", fees=".02",
                gross="4.60", ticker="KXBTC15M-TEST", reason="Test.", amount="10", limit="5", code=400)
    again = reopened(desk, *[dict(good, **{name: odd}) for name in SHOWN], good)
    try:
        again.control("start", slot=2, recipe="settle", quantity=5, budget="10")
        html = page(again)
        assert "Stop all trading" in html and "Stop slot 2" in html and "Recent activity" in html
        assert html.count("This entry can’t be read") == (len(SHOWN) if isinstance(odd, (list, dict)) else 0 if isinstance(odd, str) else 1)
        assert browser(again).get("/round", base_url=BASE).status_code == 200
    finally:
        again.db.close()


def test_an_order_and_a_self_stop_are_told_once_on_a_card(desk):
    desk.control("start", recipe="settle", quantity=5, budget="10")
    desk.step()
    card = part(page(desk), "slot-1")
    assert card.count("Waiting for Kalshi") == 1 and "Awaiting confirmation" not in card and "Don’t repeat this order" in card
    fill(desk, 5, "4.60", ".0288")
    desk.save(dict(desk.s, running=False), dict(action="Stopped for review", reason="The order book broke."))
    html = page(desk)
    assert part(html, "slot-1").count("The order book broke.") == 1 and "Up (YES)" in part(html, "slot-1")
    assert "This slot stopped itself. Its card on the desk says why." in part(html, "round-picks")
