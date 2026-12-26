"""Position summaries must describe the actual receipt, never the intended size."""

from datetime import timedelta
from decimal import Decimal as D
import json

from apex_live.picks import plan, recipe_picks
from apex_live.tests.test_desk import BASE, NOW, TICKER, desk, fill, quote
from apex_live.tests.test_multi import start
from apex_live.web import create_app


def picks(desk):
    return recipe_picks(desk.view())


def test_the_plan_says_how_a_trade_ends():
    assert "3% profit" in plan("no_stop", True) and "off" in plan("no_stop", False)
    assert "up to 4 times" in plan("build_up", True, more=True)
    for key in ("hold", "gap250_pct10", "second_opinion", "build_up"):
        assert plan(key, True) == plan(key, False) == "This recipe waits for the final result."
    assert "no longer in the app" in plan("gone", False)


def test_sent_confirmed_partial_purchase_and_stopped_hold(desk):
    assert not picks(desk)
    start(desk, 1, "settle")
    start(desk, 2, "later_hold")
    assert "side" not in picks(desk)[1]
    desk.step()
    pending = picks(desk)[1]
    assert pending["order"] == dict(side="yes", quantity="10", sent="Dec 18 · 6:05:00 PM PST", selling=False)
    assert "side" not in pending and "confirmed" not in pending
    desk.clock = lambda: NOW + timedelta(seconds=3)
    fill(desk, "3.50", "3.22", ".02")
    one, two = picks(desk).values()
    assert (one["quantity"], one["price"], one["side"]) == ("3.5", "92", "yes")
    assert one["sent"] == "6:05:00 PM PST" and one["confirmed"] == "6:05:03 PM PST"
    assert D(one["cost"]) == D("3.24") and "final result" in one["plan"]
    assert "side" not in two and "last" not in two
    desk.control("stop")
    assert picks(desk)[1]["quantity"] == "3.5" and "final result" in picks(desk)[1]["plan"]
    # A receipt can age out of the activity window. Keep the order time, never invent a fill time.
    view = desk.view()
    view["history"] = []
    assert "confirmed" not in recipe_picks(view)[1]
    view["history"] = [dict(action="Bought", slot=1, recipe="settle", ticker=TICKER, qty="0")]
    recovered = recipe_picks(view)[1]
    assert recovered["receipt_error"] and recovered["quantity"] == "3.5" and recovered["side"] == "yes"
    assert "confirmed" not in recovered and "price" not in recovered
    assert recovered["notice"] == "Trading is stopped."


def test_slot_blockers_never_look_like_normal_waiting(desk):
    start(desk, 1)
    desk.statuses[1] = "Combined round limit reached."
    assert "shared limit" in picks(desk)[1]["waiting"]
    desk.statuses[1] = "Not enough slot cash for this size."
    assert "enough cash" in picks(desk)[1]["waiting"]
    desk.save(dict(desk.s, running=False), dict(action="Stopped for review", reason="test"))
    assert picks(desk)[1]["notice"] == "This slot stopped itself. Its card on the desk says why."


def test_sale_is_separate_and_history_is_scoped_to_recipe_and_slot(desk):
    start(desk, 1, "no_stop")
    start(desk, 2, "no_stop")
    desk.step()
    fill(desk, 10, "9.20", ".05")
    desk.client.expected = D(10)
    desk.control("stop", slot=2)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.step()
    selling = picks(desk)[1]
    assert selling["order"]["selling"] and "3% profit" in selling["plan"]
    fill(desk, 4, "3.88", ".02")
    remaining = picks(desk)[1]
    assert remaining["bought"] == "10" and remaining["quantity"] == "6"
    assert remaining["remaining_risk"] == D("5.39")
    view = desk.view()
    view["slots"][0]["position"] = dict(view["slots"][0]["position"], proceeds="0")
    view["slots"][0]["exposure"] = D("9.25")
    assert recipe_picks(view)[1]["remaining_risk"] == D("9.25")
    assert D(remaining["cost"]) == D("9.25") and "order" not in remaining
    desk.client.expected = D(6)
    desk.step()
    fill(desk, 6, "5.82", ".03")
    first, second = picks(desk).values()
    assert "side" not in first and "last" not in second
    assert first["last"]["quantity"] == "10" and first["last"]["result"] == "Made $0.40"
    desk.control("stop")
    desk.control("start", recipe="settle")
    assert "last" not in picks(desk)[1]


def test_settlement_shows_last_pick_without_carrying_it_forward(desk):
    start(desk, 1, "settle")
    q = quote()
    q["bids"] = {"no": [[".919", "500"]], "yes": [[".08", "250"]]}
    q["features"].update(max_no_bid=.919, max_yes_bid=.08)
    q["entry"]["side"] = "no"
    desk.feed.write_text(json.dumps(q))
    desk.step()
    fill(desk, 7, "6.44", ".04")
    assert picks(desk)[1]["side"] == "no"
    desk.clock = lambda: NOW + timedelta(minutes=11)
    desk.client.payout = D(0)
    desk.step()
    closed = picks(desk)[1]
    assert "ticker" not in closed and "side" not in closed
    assert closed["last"]["side"] == "no" and closed["last"]["result"] == "Lost $6.48"
    assert "6:05:00 PM PST" in closed["last"]["bought"]


def test_popout_excludes_private_references_and_unfilled_orders(desk):
    start(desk, 1, "settle")
    desk.step()
    client = create_app(desk).test_client()
    assert client.get("/round?update=1", base_url=BASE).status_code == 302
    with client.session_transaction(base_url=BASE) as session:
        session.update(owner=True, csrf="not-for-the-popout")
    ref = desk.s["pending"]["payload"]["client_order_id"]
    before = desk.version
    popup = client.get("/round?update=1", base_url=BASE).get_data(as_text=True)
    assert "No purchase confirmed yet" in popup and "Up (YES)" in popup
    assert all(secret not in popup for secret in [ref, "not-for-the-popout", "accepted", "<form"])
    assert desk.version == before and len(desk.client.sent) == 1
    fill(desk, 0, 0, 0)
    assert "missed" in picks(desk)[1] and "side" not in picks(desk)[1]
    html = client.get("/", base_url=BASE).get_data(as_text=True)
    assert html.count("No contracts bought at") == 1
    assert TICKER in html and len(desk.client.sent) == 1
    desk.worker_ok = lambda: False
    stalled = client.get("/round", base_url=BASE).get_data(as_text=True)
    assert 'data-worker="delayed"' in stalled and "Positions may be out of date" in stalled
