"""The cheap leaders on synthetic prices and a synthetic exchange. Paper decides and a slot only follows. No real orders."""

from datetime import timedelta
from decimal import Decimal as D
import json
from pathlib import Path

import pytest

from apex_live.astra_rounds import capture
from apex_live.desk import Desk
from apex_live.exchange import Review
from apex_live.ledger import REMOVED
from apex_live.login import issue
from apex_live.orders import intent
from apex_live.picks import WAIT_MESSAGES, recipe_picks
from apex_live.reader import Decisions, LiveRound, scores
from apex_live.recipes import (AGAIN, NOTES, ODD, POOR, RECIPES, SKIPPED, UNCHECKED, VALUE, cheap_leader, dollars, least_cash, share_cost,
                               shares, shortfall, sizing)
from apex_live.tests.test_desk import BASE, Fake, OPEN, TICKER, fill, quote
from apex_live.web import create_app
from kalshi_btc_lab.favorites.execution import affordable
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.value.facts import CHECKS, REASONS, Facts, judge
from kalshi_btc_lab.value.ledger import Ledger as PaperLedger
from kalshi_btc_lab.value.recipes import MINUTES, RECIPES as PAPER, Bought, ceiling, wishes
from kalshi_btc_lab.value.report import Publisher, decision, seal
from kalshi_btc_lab.value.rules import RULES
from kalshi_btc_lab.value.words import SKIPS


def mark(minute, seconds=0):
    return OPEN + timedelta(minutes=minute, seconds=seconds)


ROW = dict(ticker=TICKER, open_time=quote()["open"], close_time=quote()["close"], strike_type="greater_or_equal")


def knows(minute, ask="0.90", reasons=6, side="yes", strike=97000.0, **more):
    """This side leads and is cheap, now and two minutes ago, with every reason and check. Most recipes want it at 90 cents."""
    ask, sign = D(ask), 1 if side == "yes" else -1
    index = strike + 210.55 * sign
    return Facts(**dict(dict(minute=minute, side=side, bid=ask - D(".02"), ask=ask, mid=ask - D(".01"), index=index, strike=strike, lead=(index - strike) * sign,
                             chance=.99, second=.98, edge=.03, cautious=.02, discount=.08, clock=1.0, weekend=True, tight=True, value=True, again=True,
                             reasons=REASONS[:reasons], checks=CHECKS), **more))


def told(minute, facts=None, **damage):
    """What Paper writes about one minute, by its own code."""
    facts = facts or knows(minute)
    return dict(json.loads(json.dumps(decision(ROW, minute, mark(minute), mark(minute, .15), facts, None, wishes(facts)))), **damage)


def sealed(note):
    """The same with a fitting checksum, as if Paper itself had made the mistake."""
    return dict(note, seal=seal(note))


def skipped(minute, reason):
    return json.loads(json.dumps(decision(ROW, minute, mark(minute), mark(minute, .15), None, reason, {})))


def look(minute, seconds=1.5, *, value="as told", yes="0.88", no="0.10", size="500"):
    """A quote a moment after a minute ended. Up is offered at 1 minus the best Down bid."""
    q = quote(mark(minute, seconds))
    q.update(entry=None, features=None, five=None, bids={"yes": [[yes, size]], "no": [[no, size]]},
             value=told(minute) if value == "as told" else value)
    return q


def ask(q, key="yardstick", *, since=OPEN, cash="1000", worth=None, most=100, tried=0, bought=()):
    return cheap_leader(q, RECIPES[key], parse_utc(q["stamp"]), since, D(cash), D(worth or cash), most, tried, bought)


def fits(budget, limit=".91", most=100):
    return max(n for n in range(most + 1) if share_cost(D(limit), D(n)) <= budget)


@pytest.fixture
def desk(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(quote(mark(0, 5))))
    desk = Desk(tmp_path, path, Fake(), lambda: mark(0, 5))
    desk.client.available = D(5000)
    yield desk
    desk.db.close()


def start(desk, slot=1, key="build_up", cash="1000", most=100):
    desk.control("start", slot=slot, recipe=key, budget=cash, quantity=most)


def at(desk, minute, seconds=1.5, **more):
    desk.clock = lambda: mark(minute, seconds)
    desk.feed.write_text(json.dumps(look(minute, seconds, **more)))


def filled(desk, price=".90", slot=1):
    """The exchange fills the whole order at one price."""
    count = D(desk.slots[slot]["pending"]["payload"]["count"])
    fill(desk, count, count * D(price), ".05")
    desk.client.expected += count
    return count


def wants(minute, share):
    """As many reasons as Build-up needs to hold this share."""
    return told(minute, knows(minute, reasons=RECIPES["build_up"].steps.index(D(share))))


@pytest.mark.parametrize("recipe", PAPER, ids=lambda r: r.key)
@pytest.mark.parametrize("cash", ("100", "2000"))
def test_the_order_is_papers_with_the_money_of_the_slot(recipe, cash):
    price = D(dict(near_sure="0.905", calm_leader="0.905", seventies="0.75").get(recipe.key, "0.90"))
    order, why = ask(look(5, value=told(5, knows(5, price)), yes=str(price - D(".02")), no=str(1 - price)), recipe.key, cash=cash)
    share, most = recipe.steps[-1] if recipe.steps else recipe.share, ceiling(price)
    budget = D(cash) * share
    if budget < share_cost(most, D(1)):
        assert (order, why) == (None, POOR)
        return
    side, limit, count, spent = order
    assert why is None and (side, limit, spent) == ("yes", price + D(".01"), share) and count == fits(budget, most)
    # Live keeps back a little more for fees, so it can be one contract short of Paper.
    assert min(100, affordable(limit, budget, D(1))) - 1 <= count <= affordable(limit, budget, D(1))


class Steady:
    """Bitcoin stands far above the price to beat and hardly moves, so every price for Up is a bargain."""
    at = staticmethod(lambda second: 97210.55)
    moves = staticmethod(lambda moment, minutes: 0.0)
    variances = staticmethod(lambda second: {5: .01, 15: .01, 60: .01, 240: .01})


def cheapest(recipe):
    """The lowest price at which a recipe buys when everything else is right. Paper's own judge says from where on it calls a price cheap."""
    opened = int(OPEN.timestamp())
    for tenths in range(500, 1000):
        price = D(tenths) / 1000
        below = price - D(".01")
        cheap = judge(5, opened, opened + 299, (below, 1 - price), Steady, 97000.0, lambda *_: below, {}, False, None).value
        if recipe.wants(knows(5, price, value=cheap, again=cheap)):
            return price


@pytest.mark.parametrize("recipe", PAPER, ids=lambda r: r.key)
def test_the_least_cash_buys_exactly_one_contract_at_the_lowest_price(recipe):
    price, need = cheapest(recipe), least_cash(recipe.key)
    q, less = look(5, value=told(5, knows(5, price)), yes=str(price - D(".02")), no=str(1 - price)), need - D(".0001")
    assert ask(q, recipe.key, cash=need)[0] == ("yes", price + D(".01"), 1, recipe.share) and shortfall(recipe.key, 100, need) is None
    assert ask(q, recipe.key, cash=less) == (None, POOR)
    assert shortfall(recipe.key, 100, less) == dict(have=less, need=need, quantity=None, fits=0, share=recipe.share)


def test_the_guide_names_the_least_and_the_most_of_these_amounts():
    names = [min(VALUE, key=least_cash), max(VALUE, key=least_cash)]
    assert names == ["eight_checks", "in_thirds"]
    few, many = (f"{dollars(least_cash(key), up=True)} for **{RECIPES[key].name}**" for key in names)
    assert f"That takes from {few} to {many}." in (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")


def test_the_slots_own_limit_and_its_free_cash_come_first():
    assert ask(look(5), "eight_checks", most=3)[0][2] == 3
    # The share is of cash and open position together, but only free cash can be spent.
    assert ask(look(5), "eight_checks", cash="10", worth="1000")[0][2] == fits(10)
    assert ask(look(5), "eight_checks", cash="0", worth="1000") == ask(look(5), cash="-3", worth="1000") == (None, POOR)


@pytest.mark.parametrize("q,more,why", [
    (look(0, 30, value=None), {}, NOTES["first"]),
    (look(14, value=None), {}, NOTES["last"]),
    (look(3, 2, value=None), {}, NOTES["checking"]),
    (look(3, 2, value=told(2)), {}, NOTES["checking"]),
    (look(3, 5.5, value=told(2)), {}, NOTES["silent"]),
    (look(3, value=told(3, rules="other")), {}, NOTES["versions"]),
    (look(3, value=told(3, knows(3, value=False))), {}, NOTES["nothing"]),
    (look(3), dict(tried=3), NOTES["used"]),
    (look(3), dict(since=mark(3, .2)), NOTES["unready"]),
    (look(3, 5.01), {}, NOTES["passed"]),
    (look(3), dict(bought=[Bought(2, "yes", D(".015"))]), NOTES["enough"]),
    (look(3, no="0.05"), {}, NOTES["price"]),
    (look(3, value=told(3, knows(3, "0.8855")), no="0.12"), {}, AGAIN),
    (look(3), dict(cash="20"), POOR),
    (look(3, value=skipped(3, "a_new_reason")), {}, UNCHECKED),
    *((look(3, value=skipped(3, code)), {}, SKIPPED[code]) for code in SKIPS),
])
def test_a_slot_always_says_why_it_does_not_buy(desk, q, more, why):
    assert ask(q, **more) == (None, why)
    # The page passes the reason on.
    start(desk)
    desk.statuses[1] = why
    assert recipe_picks(desk.view())[1]["waiting"] == WAIT_MESSAGES.get(why, why)


def test_only_standard_rounds_are_followed():
    q = look(3)
    q.update(open=utc_iso(mark(1)), close=utc_iso(mark(16)))
    assert ask(q) == (None, ODD)


@pytest.mark.parametrize("change", [
    # Written before the minute ended, or not yet.
    dict(told=utc_iso(mark(2, 59))), dict(told=utc_iso(mark(3, 11.5))), dict(told=None), dict(at=utc_iso(mark(2))), dict(at=utc_iso(mark(3, 1))),
    dict(open=utc_iso(mark(-15))), dict(close=utc_iso(mark(30))), dict(close=None), dict(ticker=TICKER.replace("-15", "-30")),
    # A higher price or another share than the facts allow.
    dict(limit="0.99"), dict(limit="0.92"), dict(limit="0"), dict(limit="NaN"), dict(limit=None), dict(limit="cheap"),
    dict(wants=dict(yardstick="0.5")), dict(wants={}), dict(wants=None), dict(wants=told(3)["wants"] | dict(yardstick="0.04")),
    *(dict(facts=facts) for facts in (None, {}, [], 7, "facts")),
    *(dict(facts=told(3)["facts"] | wrong) for wrong in (
        dict(minute=2), dict(side="no"), dict(side="up"), dict(side=None), dict(index=96789.45), dict(strike=97500.0), dict(lead=-210.55), dict(ask="0.97"),
        dict(ask=None), dict(value=False), dict(edge="high"), dict(reasons=7), dict(reasons=["held"] * 6), dict(reasons=["held"] * 7), dict(more=1))),
])
def test_a_decision_that_does_not_fit_together_never_buys(change):
    assert ask(look(3))[0]
    for note in (told(3) | change, sealed(told(3) | change)):
        assert ask(look(3, value=note)) == (None, UNCHECKED)


def test_damage_to_any_single_value_shows():
    assert ask(look(3, value=told(3, seal=None))) == (None, UNCHECKED)
    note = told(3)
    for key in note["facts"]:
        assert ask(look(3, value=note | dict(facts=note["facts"] | {key: "?"}))) == (None, UNCHECKED)
        assert ask(look(3, value=note | dict(facts={k: v for k, v in note["facts"].items() if k != key}))) == (None, UNCHECKED)
    for key in note:
        assert ask(look(3, value=note | {key: "?"}))[0] is None


@pytest.mark.parametrize("facts", [dict(reasons=["held"] * 7), dict(edge=None), dict(side="?")])
def test_a_damaged_decision_skips_the_minute_and_the_slot_goes_on(desk, facts):
    start(desk, key="yardstick")
    for note in (told(3) | dict(facts=told(3)["facts"] | facts), sealed(told(3) | dict(facts=told(3)["facts"] | facts))):
        at(desk, 3, value=note)
        desk.tick()
        assert desk.slots[1]["running"] and desk.statuses[1] == UNCHECKED and not desk.client.sent
    at(desk, 4)
    desk.tick()
    assert len(desk.client.sent) == 1


def test_every_side_and_minute_of_a_decision_is_checked():
    down = knows(3, side="no")
    assert ask(look(3, value=told(3, down), yes="0.10", no="0.88"))[0][0] == "no"
    assert MINUTES[-1] == 13 and ask(look(13), "eight_checks")[0] and ask(look(14), "eight_checks") == (None, NOTES["last"])
    # The decision of the minute before can say nothing about this one, even with a new number on it.
    assert ask(look(4, value=dict(told(3), minute=4))) == (None, UNCHECKED)


def test_what_was_bought_before_counts():
    one, two = Bought(3, "yes", D(".0075")), Bought(4, "yes", D(".015"))
    assert ask(look(5, value=wants(5, "0.0225")), "build_up", bought=[one])[0][3] == D(".015")
    assert ask(look(5, value=wants(5, "0.0225")), "build_up", bought=[one, two]) == (None, NOTES["enough"])
    assert ask(look(5, value=wants(5, "0.035")), "build_up", bought=[one] * 4) == (None, NOTES["enough"])
    assert ask(look(4), "in_thirds", bought=[Bought(3, "yes", D(".01"))]) == (None, NOTES["enough"])
    assert ask(look(5), "in_thirds", bought=[Bought(3, "yes", D(".01"))])[0][3] == D(".01")
    # The lead changed. The other side is never bought.
    assert ask(look(5), "in_thirds", bought=[Bought(3, "no", D(".01"))]) == (None, NOTES["enough"])


def test_the_page_says_how_much_a_recipe_spends():
    assert shares("hold") is None and shares("gap250_pct25") == (25, 25) and shares("yardstick") == (D("1.5"), D("1.5"))
    assert shares("build_up") == (D(".5"), D("3.5")) and shares("in_thirds") == (1, 1)
    assert sizing("build_up", 7) == "Up to 3.5% of its money per round, in up to 4 buys, at most 7 contracts per buy"
    assert sizing("in_thirds", 7) == "1% of its money each time, in up to 3 buys, at most 7 contracts per buy"
    assert sizing("yardstick", 7) == "1.5% of its money per round, at most 7 contracts per buy"
    assert sizing("gap250_pct25", 7) == "Up to 25% of its cash, at most 7 contracts" and sizing("hold", 7) == "7 contracts per buy"


def test_one_round_with_several_buys_a_restart_and_the_result(desk):
    start(desk)
    at(desk, 2, value=told(2, knows(2, reasons=1)))
    desk.step()
    assert desk.statuses[1] == NOTES["nothing"] and not desk.client.sent
    at(desk, 3, value=wants(3, "0.0075"))
    desk.step()
    sent = desk.client.sent[0]
    assert (sent["side"], sent["count"], sent["price"], sent["time_in_force"], sent["reduce_only"]) == (
        "bid", f"{fits(D('7.5'))}.00", "0.9100", "immediate_or_cancel", False)
    first = filled(desk)
    assert desk.slots[1]["round"] == dict(ticker=TICKER, recipe="build_up", minute=3, buys=[dict(minute=3, side="yes", share="0.0075")])
    # Nothing more in this minute.
    at(desk, 3, 4)
    desk.step()
    assert len(desk.client.sent) == 1 and desk.statuses[1] == "Holding. It can buy more in this round."
    # The program restarts. It still knows what this round holds.
    restored = Desk(desk.home, desk.feed, desk.client, lambda: mark(3, 30))
    try:
        cost = first * D(".90") + D(".05")
        assert D(restored.slots[1]["position"]["cost"]) == cost
        at(restored, 4, value=wants(4, "0.0225"), no="0.09")
        restored.step()
        # Three quarters of a percent are in. The rest is a share of cash and position together.
        assert D(restored.client.sent[1]["count"]) == fits(D(15)) and restored.slots[1]["pending"]["share"] == "0.0150"
        second = filled(restored, ".91")
        pos = restored.slots[1]["position"]
        assert D(pos["qty"]) == first + second and D(pos["cost"]) == cost + second * D(".91") + D(".05")
        assert pos["at"] == utc_iso(mark(3, 1.5)) and [b["minute"] for b in restored.slots[1]["round"]["buys"]] == [3, 4]
        pick = recipe_picks(restored.view())[1]
        average = (first * D(".90") + second * D(".91")) * 100 / (first + second)
        assert (pick["buys"], pick["bought"], pick["price"]) == (2, str(int(first + second)), format(average.quantize(D(".01")).normalize(), "f"))
        assert "up to 4 times" in pick["plan"]
        for minute, share in ((5, "0.03"), (6, "0.035")):
            at(restored, minute, value=wants(minute, share))
            restored.step()
            filled(restored)
        # Four buys are the most.
        at(restored, 7, value=wants(7, "0.035"))
        restored.step()
        assert len(restored.client.sent) == 4 and restored.statuses[1] == "Holding to settlement."
        assert recipe_picks(restored.view())[1]["plan"] == "This recipe waits for the final result."
        held = restored.slots[1]["position"]
        restored.client.payout = D(held["qty"])
        restored.clock = lambda: mark(16)
        restored.step()
        state = restored.slots[1]
        assert (state["trades"], state["wins"], state["position"]) == (1, 1, None) and state["running"]
        assert D(state["cash"]) == 1000 - D(held["cost"]) + D(held["qty"])
        last = recipe_picks(restored.view())[1]["last"]
        assert last["quantity"] == str(int(D(held["qty"])))
    finally:
        restored.db.close()


def test_a_try_that_bought_nothing_uses_up_only_its_minute(desk):
    start(desk, key="yardstick")
    at(desk, 3)
    desk.step()
    fill(desk, 0, 0, 0)
    at(desk, 3, 3)
    desk.step()
    assert len(desk.client.sent) == 1 and desk.statuses[1] == NOTES["used"]
    at(desk, 4)
    desk.step()
    assert len(desk.client.sent) == 2
    filled(desk)
    at(desk, 5)
    desk.step()
    assert len(desk.client.sent) == 2 and desk.statuses[1] == "Holding to settlement."


def test_an_order_that_did_not_leave_in_time_waits_for_the_next_minute(desk):
    start(desk, key="yardstick")
    at(desk, 3, 4.9)
    save = desk.save

    def slow(state, event):
        save(state, event)
        if event and event["action"] == "Sending order":
            desk.clock = lambda: mark(3, 5.05)
    desk.save = slow
    desk.step()
    assert not desk.client.sent and not desk.slots[1]["pending"] and desk.statuses[1] == NOTES["passed"]
    assert desk.view()["history"][0]["action"] == "Ran out of time. Nothing was sent."
    desk.save = save
    at(desk, 4)
    desk.step()
    assert len(desk.client.sent) == 1


@pytest.mark.parametrize("news", [None, told(3, limit="0.92"), told(3, knows(3, "0.91")), told(3, knows(3, reasons=5)), skipped(3, "brti")],
                         ids=["gone", "damaged", "price", "reasons", "skipped"])
def test_a_decision_that_changes_during_the_account_check_stops_the_order(desk, news):
    start(desk, key="yardstick")
    at(desk, 3, 3)
    desk.client.check_position = lambda *a: desk.feed.write_text(json.dumps(look(3, 3, value=news)))
    desk.step()
    assert not desk.client.sent and desk.slots[1]["running"] and not desk.slots[1]["pending"]


def test_a_decision_that_is_gone_right_before_the_order_leaves_stops_it(desk):
    start(desk, key="yardstick")
    at(desk, 3)
    save = desk.save

    def withdrawn(state, event):
        save(state, event)
        if event and event["action"] == "Sending order":
            desk.feed.write_text(json.dumps(look(3, value=None)))
    desk.save = withdrawn
    desk.step()
    assert not desk.client.sent and not desk.slots[1]["pending"] and desk.slots[1]["running"]


@pytest.mark.parametrize("change", [dict(floor_strike=97050.5), dict(floor_strike=None), dict(strike_type="less")])
def test_kalshis_own_record_must_show_the_price_to_beat_paper_used(desk, change):
    start(desk, key="yardstick")
    at(desk, 3)
    market = desk.client.market
    desk.client.market = lambda ticker: dict(market(ticker), **change)
    desk.step()
    assert not desk.client.sent and "another price to beat" in desk.statuses[1] and desk.slots[1]["running"]


def test_another_recipe_or_a_sale_outside_ends_the_round_for_the_slot(desk):
    start(desk, key="yardstick")
    at(desk, 3)
    desk.step()
    fill(desk, 0, 0, 0)
    desk.control("stop")
    desk.control("start", recipe="paused_price")
    at(desk, 4)
    desk.step()
    assert len(desk.client.sent) == 1 and "done" in desk.statuses[1]
    # Bought, then sold by hand on Kalshi. The slot is flat, and this round is over for it.
    desk.control("stop")
    done = dict(desk.slots[1], recipe="build_up", running=True, round=dict(ticker=TICKER, recipe="build_up", minute=3, buys=[
        dict(minute=3, side="yes", share="0.0075")]))
    desk.save(done, None)
    at(desk, 5)
    desk.step()
    assert len(desk.client.sent) == 1 and "done" in desk.statuses[1]


def test_no_more_buys_once_the_owner_only_wants_to_finish_the_trade(desk):
    start(desk)
    at(desk, 3, value=wants(3, "0.0075"))
    desk.step()
    held = filled(desk)
    desk.control("pause_buys")
    at(desk, 4, value=wants(4, "0.035"))
    desk.step()
    assert len(desk.client.sent) == 1 and desk.statuses[1] == "Holding to settlement."
    desk.client.payout = held
    desk.clock = lambda: mark(16)
    desk.step()
    assert not desk.slots[1]["running"] and desk.slots[1]["wins"] == 1


def test_an_added_purchase_without_an_answer_never_blocks_the_result_of_the_first(desk):
    start(desk)
    at(desk, 3, value=wants(3, "0.0075"))
    desk.step()
    first = filled(desk)
    cash = D(desk.slots[1]["cash"])
    at(desk, 4, value=wants(4, "0.035"))
    desk.client.fail = True
    desk.tick()
    view = desk.view()["slots"][0]
    assert view["pending"] and not view["selling"] and view["position"] and view["available"] < cash
    pick = recipe_picks(desk.view())[1]
    assert pick["order"]["selling"] is False and pick["side"] == "yes" and D(pick["quantity"]) == first
    # The round ends. Kalshi shows that the second order never arrived.
    asked = []
    desk.client.verified_unsent_buy = lambda pos, pending, rows: asked.append((D(pos["qty"]), len(rows))) or True
    desk.client.payout = first
    desk.clock = lambda: mark(16)
    desk.due = dict.fromkeys(desk.due, 0)
    desk.step()
    desk.step()
    state = desk.slots[1]
    assert asked == [(first, 1)] and not state["pending"] and not state["position"] and not state["running"]
    assert D(state["cash"]) == cash + first and state["trades"] == state["wins"] == 1


def test_the_round_limit_counts_every_buy(desk):
    start(desk)
    desk.control("cap", cap=D("12"))
    at(desk, 3, value=wants(3, "0.0075"))
    desk.step()
    filled(desk)
    at(desk, 4, value=wants(4, "0.0225"))
    desk.step()
    assert len(desk.client.sent) == 1 and desk.statuses[1] == "Combined round limit reached."


def test_a_sale_goes_before_new_purchases(desk):
    start(desk, 1, "yardstick")
    start(desk, 2, "no_stop", cash="100", most=10)
    pos = dict(ticker=TICKER, side="yes", qty="10", cost="8.00", proceeds="0", at=utc_iso(mark(2)), close=quote()["close"])
    desk.save(dict(desk.slots[2], position=pos, cash="92", last_market=TICKER), None)
    desk.client.expected = D(10)
    at(desk, 3)
    desk.step()
    assert desk.client.sent[0]["reduce_only"] and desk.slots[2]["pending"]


def test_four_slots_follow_one_decision_within_five_seconds(desk, monkeypatch):
    """Every request takes 80 ms and the worker looks every 150 ms, as measured on the server."""
    from types import SimpleNamespace
    for slot, key in enumerate(("yardstick", "calm_leader", "build_up", "in_thirds"), 1):
        start(desk, slot, key)
    now = [mark(3, .9)]
    desk.clock = lambda: now[0]
    monkeypatch.setattr("apex_live.desk.time", SimpleNamespace(monotonic=lambda: now[0].timestamp()))
    times = []

    def show():
        desk.feed.write_text(json.dumps(look(3, (now[0] - mark(3)).total_seconds() - .05, value=told(3, knows(3, "0.905")))))

    def wait(requests=1):
        now[0] += timedelta(milliseconds=80 * requests)
        show()
    real, market, submit = desk.client.available, desk.client.market, desk.client.submit
    desk.client.balance = lambda: (wait(2), real)[1]
    desk.client.market = lambda ticker: (wait(), market(ticker))[1]
    desk.client.check_position = lambda *a: wait(2)

    def send(payload):
        times.append((now[0] - mark(3)).total_seconds())
        wait()
        return submit(payload)

    def resolve(pending):
        wait(2)
        n = D(pending["payload"]["count"])
        return dict(qty=str(n), gross=str(n * D(".90")), fees="0.05", order_id="synthetic")
    desk.client.submit, desk.client.resolve = send, resolve
    while now[0] < mark(3, 8):
        now[0] += timedelta(milliseconds=150)
        show()
        desk.tick()
    print("Orders left after", times)
    assert times == sorted(times) and times[-1] < 5 and len(times) == 4
    assert all(s["running"] for s in desk.slots.values())


# A recipe that is no longer in the app.

def old(desk, **more):
    """The desk starts again after an update that removed this slot's recipe."""
    desk.save(dict(desk.slots[1], recipe="gone", **more), None)
    return Desk(desk.home, desk.feed, desk.client, desk.clock)


def page(desk):
    client = create_app(desk).test_client()
    client.get("/signin", base_url=BASE)
    with client.session_transaction(base_url=BASE) as session:
        token = session["csrf"]
    client.post("/signin", base_url=BASE, data=dict(csrf=token, code=issue(desk.home)), headers={"Origin": BASE})
    return client.get("/", base_url=BASE).get_data(as_text=True)


def test_a_slot_with_a_removed_recipe_stops_and_keeps_its_money(desk):
    start(desk, key="hold", cash="40", most=40)
    start(desk, 2, "yardstick")
    restored = old(desk, net="-3", basis="43")
    try:
        state = restored.slots[1]
        assert not state["running"] and (state["cash"], state["net"], state["recipe"]) == ("40", "-3", "gone")
        assert restored.statuses[1] == REMOVED and restored.slots[2]["running"]
        assert restored.view()["history"][0]["action"] == "Recipe removed. Stopped."
        html = page(restored)
        assert "Choose a recipe" in html and "Removed recipe" in html and REMOVED in html
        with pytest.raises(Review):
            restored.control("start")
        with pytest.raises(Review, match="at least .55.40"):
            restored.control("start", recipe="yardstick")
        restored.control("start", recipe="eight_checks")
        assert restored.slots[1]["running"] and D(restored.slots[1]["cash"]) == 40
        # A second start changes nothing more.
        again = Desk(desk.home, desk.feed, desk.client, desk.clock)
        assert again.slots[1]["running"] and again.slots[1]["rev"] == restored.slots[1]["rev"]
        again.db.close()
    finally:
        restored.db.close()


def test_the_open_trade_of_a_removed_recipe_waits_for_its_result(desk):
    start(desk, key="no_stop", cash="100", most=10)
    pos = dict(ticker=TICKER, side="yes", qty="10", cost="8.00", proceeds="0", at=utc_iso(mark(2)), close=quote()["close"])
    desk.client.expected = D(10)
    restored = old(desk, position=pos, cash="92", last_market=TICKER)
    try:
        at(restored, 9)
        restored.step()
        assert not restored.client.sent and not restored.slots[1]["running"]
        with pytest.raises(Review, match="no longer in the app"):
            restored.control("resume_sales", reference=TICKER)
        html = page(restored)
        assert "The trade waits for the final result" in html and "Manage this trade only" not in html
        restored.client.payout = D(10)
        restored.clock = lambda: mark(16)
        restored.step()
        state = restored.slots[1]
        assert D(state["cash"]) == 102 and not state["position"] and restored.statuses[1] == REMOVED
    finally:
        restored.db.close()


def test_an_order_of_a_removed_recipe_is_still_looked_up(desk):
    start(desk, key="hold", cash="100", most=10)
    req = intent(TICKER, "yes", D(10), D(".92"), "buy", quote()["close"], mark(5))
    restored = old(desk, pending=dict(req, reserve="9.40"), last_market=TICKER)
    try:
        assert restored.view()["totals"]["reserved"] == D("9.40")
        fill(restored, 10, "9.20", ".05")
        state = restored.slots[1]
        assert D(state["position"]["qty"]) == 10 and D(state["cash"]) == D("90.75") and not state["running"]
    finally:
        restored.db.close()


# The reader passes on what Paper wrote.

FACTS = knows(3, strike=97000.12)


def paper(tmp_path):
    """Paper's own report code writes the files, so a change of the format shows here."""
    ledger = PaperLedger(tmp_path / "wallets.db", OPEN, OPEN)
    (tmp_path / "value").mkdir()
    return ledger, Publisher(ledger, tmp_path / "value")


def tell(publisher, minute=3, *, ticker=TICKER, facts=FACTS, reason=None):
    publisher.tell(row=dict(ROW, ticker=ticker), minute=minute, at=mark(minute), now=mark(minute, 1), facts=facts, reason=reason,
                   wanted=wishes(facts) if facts else {})


def round_():
    return LiveRound(dict(Fake().market(TICKER), ticker=TICKER), OPEN)


def test_a_slot_buys_what_papers_file_says(tmp_path, desk):
    (tmp_path / "paper").mkdir()
    ledger, publisher = paper(tmp_path / "paper")
    news, current = Decisions(tmp_path / "paper/value/now.json"), round_()
    assert news.newest() is None and current.hear(news.newest()) is False
    tell(publisher)
    assert current.hear(news.newest()) is True and current.hear(news.newest()) is False
    assert current.value == json.loads((tmp_path / "paper/value/now.json").read_text())
    assert (current.value["limit"], current.value["wants"]["yardstick"], current.value["facts"]["strike"]) == ("0.91", "0.015", 97000.12)
    start(desk, key="yardstick")
    market = desk.client.market
    desk.client.market = lambda ticker: dict(market(ticker), floor_strike=97000.12)
    at(desk, 3, value=current.value)
    desk.step()
    assert D(desk.client.sent[0]["count"]) == fits(15)
    # A minute Paper could not judge has no side and no price. It replaces the last one all the same.
    tell(publisher, 4, facts=None, reason="brti")
    assert current.hear(news.newest()) and ask(look(4, value=current.value)) == (None, SKIPPED["brti"])
    ledger.close()


DAMAGED = ("{", "[]", "7", "null", "[" * 99999, json.dumps(dict(ticker=TICKER)), json.dumps(told(3)).replace('"0.91"', '"0.92"'),
           json.dumps(dict(told(3), facts=json.loads("[" * 500 + "]" * 500))), *(json.dumps(told(3)).replace('"clock": 1.0', f'"clock": {number}') for number in ("NaN", "1e999")))


def test_the_reader_takes_a_decision_back_when_the_file_no_longer_shows_it(tmp_path):
    ledger, publisher = paper(tmp_path)
    path, current = tmp_path / "value/now.json", round_()
    news = Decisions(path)
    tell(publisher, ticker=TICKER.replace("-15", "-30"))
    assert not current.hear(news.newest()) and current.value is None
    for change in (*(lambda text=text: path.write_text(text) for text in DAMAGED), path.unlink, lambda: tell(publisher, ticker=TICKER.replace("-15", "-30"))):
        tell(publisher)
        assert current.hear(news.newest()) and current.value["limit"] == "0.91"
        change()
        assert current.hear(news.newest()) and current.value is None
        assert not current.hear(news.newest())
    # The same decision written once more is no news.
    tell(publisher)
    assert current.hear(news.newest())
    tell(publisher)
    assert not current.hear(news.newest()) and current.value["limit"] == "0.91"
    ledger.close()


@pytest.mark.parametrize("change", ["gone", "damaged", "another round"])
def test_paper_takes_a_decision_back_while_the_account_is_checked(tmp_path, desk, change):
    """The whole way: Paper's file, the reader, the feed and the desk."""
    (tmp_path / "paper").mkdir()
    ledger, publisher = paper(tmp_path / "paper")
    path, current = tmp_path / "paper/value/now.json", round_()
    news = Decisions(path)
    current.quote = look(3, value=None)

    def read():
        if current.hear(news.newest()):
            desk.feed.write_text(json.dumps(current.quote))
    start(desk, key="yardstick")
    tell(publisher, facts=knows(3))
    desk.clock = lambda: mark(3, 1.6)
    read()

    def check_position(*args):
        if change == "gone":
            path.unlink()
        elif change == "damaged":
            path.write_text(path.read_text()[:-9])
        else:
            tell(publisher, facts=knows(3), ticker=TICKER.replace("-15", "-30"))
        read()
    checked, desk.client.check_position = desk.client.check_position, check_position
    desk.step()
    assert not desk.client.sent and desk.slots[1]["running"] and desk.statuses[1] == NOTES["checking"]
    # Paper writes it again in time, so the slot buys after all.
    desk.client.check_position = checked
    tell(publisher, facts=knows(3))
    read()
    desk.step()
    assert len(desk.client.sent) == 1
    ledger.close()


def test_a_decision_travels_with_the_quote_that_is_out_and_every_later_one(tmp_path):
    ledger, publisher = paper(tmp_path)
    news, current = Decisions(tmp_path / "value/now.json"), round_()

    def frame(seconds, seq):
        ts = mark(3, seconds)
        return current.consume(dict(session_id="t", received_at_utc=utc_iso(ts), batch_eval_boundary=True, l2_clear_gen=1, ticker_active=True, eval_fee_confirmed=True,
                                    eval_fee_multiplier="1", ws_message=dict(type="orderbook_snapshot", sid=1, seq=seq, sending_ts_ms=int(ts.timestamp() * 1000),
                                                                             msg=dict(market_ticker=TICKER, yes_dollars_fp=[[".88", "500"]], no_dollars_fp=[[".10", "500"]]))), ts)
    q = frame(.5, 1)
    assert q["value"] is None
    tell(publisher)
    assert current.hear(news.newest()) and current.quote == dict(q, value=current.value)
    assert frame(2, 2)["value"] == current.value
    (tmp_path / "value/now.json").unlink()
    assert current.hear(news.newest()) and current.quote["value"] is None and frame(3, 3)["value"] is None
    ledger.close()


def test_practice_results_include_the_cheap_leaders(tmp_path):
    ledger, publisher = paper(tmp_path)
    publisher.publish("Waiting for the next game", OPEN + timedelta(hours=30))
    found = scores(tmp_path)
    assert set(found) == set(VALUE)
    assert found["yardstick"] == dict(as_of=utc_iso(OPEN + timedelta(hours=30)), start="2000.0000", net="0.0000", wins=0, trades=0, days=2)
    ledger.close()


def test_round_summaries_add_up_several_buys(desk):
    start(desk)
    before = desk.view()
    at(desk, 3, value=wants(3, "0.0075"))
    desk.step()
    first = filled(desk)
    at(desk, 4, value=wants(4, "0.0225"))
    desk.step()
    waiting = desk.view()
    now = int(mark(4, 3).timestamp())
    market = dict(now=now * 1000, market=dict(open=int(OPEN.timestamp()) * 1000, close=int(mark(15).timestamp()) * 1000, ticker=TICKER, target=97000,
                                              strike_type="greater_or_equal"),
                  price=dict(at=now * 1000, value=97100, average=97090), asks=dict(at=now * 1000, yes=90, no=12), points=[])

    def values(view):
        return {k: v[1] for k, v in capture(before, view, market, now)["scopes"]["1"]["values"].items()}
    asked = values(waiting)
    assert D(asked["Waiting to buy"]) == D(waiting["slots"][0]["pending_qty"]) and D(asked["Waiting to sell"]) == 0
    assert "Most per buy" in asked and D(asked["Contracts bought"]) == first
    second = filled(desk, ".91")
    done = values(desk.view())
    assert D(done["Contracts bought"]) == first + second
    assert D(done["Cost with fees"]) == first * D(".90") + second * D(".91") + D(".10")
