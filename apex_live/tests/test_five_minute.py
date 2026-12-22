"""The five-minute recipes on synthetic prices and a synthetic exchange. No real orders."""

from datetime import timedelta
from decimal import Decimal as D
import json
import sqlite3

import pytest

from apex_live.desk import Desk
from apex_live.reader import LiveRound, scores
from apex_live.recipes import FAVORITES, QUIET, RECIPES, SIMULATED, ALL, describe, five_minute, most_it_can_cost
from apex_live.tests.test_desk import BASE, Fake, OPEN, TICKER, fill, quote
from kalshi_btc_lab.economics import net_buy_cost
from kalshi_btc_lab.favorites.execution import order_for
from kalshi_btc_lab.favorites.recipes import KEYS
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.site import words
from kalshi_btc_lab.time_utils import parse_utc, utc_iso

CUTOFF = OPEN + timedelta(minutes=10)
EARLY = CUTOFF - timedelta(hours=1)


def signal(gap="210.5", side="yes", **more):
    return dict(cutoff=utc_iso(CUTOFF), side=side, gap=gap, **more)


def after(seconds=1, *, five=signal(), yes="0.90", no="0.08", size="500"):
    """A quote after the cutoff. Up is offered at 1 minus the best Down bid."""
    q = quote(CUTOFF + timedelta(seconds=seconds))
    q.update(entry=None, features=None, bids={"yes": [[yes, size]], "no": [[no, size]]})
    return dict(q, five=five) if five else q


def ask(q, key="gap200_pct10", now=None, *, since=EARLY, cash="100", most=100):
    return five_minute(q, RECIPES[key], now or parse_utc(q["stamp"]), since, D(cash), most)


@pytest.fixture
def desk(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(after()))
    desk = Desk(tmp_path, path, Fake(), lambda: CUTOFF - timedelta(minutes=1))
    path.write_text(json.dumps(quote(CUTOFF - timedelta(minutes=1))))
    yield desk
    desk.db.close()


def start(desk, slot=1, key="gap200_pct10", cash="100", most=100):
    desk.client.available = D(1000)
    desk.control("start", slot=slot, recipe=key, budget=cash, quantity=most)


def at(desk, seconds, **more):
    desk.clock = lambda: CUTOFF + timedelta(seconds=seconds)
    desk.feed.write_text(json.dumps(after(seconds, **more)))


def test_live_has_every_recipe_paper_has_and_only_the_simulations_stay_out():
    assert set(FAVORITES) == set(KEYS) and len(ALL) == 57 and len(RECIPES) == 55
    assert set(ALL) - set(RECIPES) == SIMULATED == {"slow", "half"}
    assert all(RECIPES[k].hold and (RECIPES[k].gap, RECIPES[k].percent) == (KEYS[k].gap, KEYS[k].percent) for k in KEYS)
    assert not set(QUIET) & set(FAVORITES)
    text = describe(RECIPES["gap150_pct25"])
    assert "5 minutes left" in text and "$150" in text and "25%" in text and "no early sale" in text


@pytest.mark.parametrize("percent", (5, 10, 25, 50, 100))
@pytest.mark.parametrize("asks", [[("0.92", "500")], [("0.92", "3"), ("0.93", "4.5"), ("0.97", "80")], [("0.99", "30")], [("0.52", "2"), ("0.60", "700")]])
def test_the_order_is_the_one_paper_would_send_up_to_a_hundred(percent, asks):
    q = after()
    q["bids"] = {"yes": [["0.01", "5"]], "no": [[str(1 - D(p)), n] for p, n in asks]}
    order, why = ask(q, f"gap200_pct{percent}", cash="90")
    paper, _ = order_for([(D(p), D(n)) for p, n in asks], D(90) * percent / 100, D(1))
    wanted = min(paper[0], 100)
    assert why is None and order[0] == "yes" and wanted - 1 <= order[2] <= wanted
    assert order[1] == paper[1] or wanted < paper[0] and order[1] < paper[1]
    assert most_it_can_cost(order[1], order[2]) <= D(90) * percent / 100
    assert net_buy_cost(order[1], order[2]) < most_it_can_cost(order[1], order[2])
    # The slot's own limit wins, at the lowest price that fills it.
    capped, _ = ask(q, f"gap200_pct{percent}", cash="90", most=2)
    assert capped[2] == min(2, order[2]) and capped[1] <= order[1]


def test_down_is_bought_when_bitcoin_is_below():
    order, why = ask(after(five=signal(side="no"), yes="0.06", no="0.93"))
    assert why is None and order[0] == "no" and order[1] == D("0.94")


def test_only_the_first_five_seconds_count():
    assert ask(after(-1))[0] is None and "five minutes" in ask(after(-1))[1]
    assert ask(after(0))[0] is None
    assert ask(after(5))[0]
    for late in (after(5.01), after(200)):
        assert ask(late)[0] is None and "passed" in ask(late)[1]
    # An order started after the moment waits for the next round, as on Paper.
    assert ask(after(2), since=CUTOFF + timedelta(seconds=1))[0] is None


@pytest.mark.parametrize("five,words_", [(None, "Checking"), (signal("199.99"), "too close"), (dict(cutoff=utc_iso(CUTOFF), reason="brti"), "fresh Bitcoin price"),
                                         (dict(cutoff=utc_iso(CUTOFF), reason="strike"), "price to beat"), (signal("0", None), "too close")])
def test_no_signal_never_buys_and_says_why(five, words_):
    order, why = ask(after(five=five))
    assert order is None and words_ in why
    if five:
        assert ask(after(300, five=five))[1] == why, "the reason stays until the round ends"


def test_exactly_at_the_gap_counts():
    assert ask(after(five=signal("200")))[0] and not ask(after(five=signal("200")), "gap250_pct10")[0]


def test_a_signal_from_another_round_or_a_broken_book_stops_for_review():
    from apex_live.exchange import Review
    for q in (after(five=dict(signal(), cutoff=utc_iso(CUTOFF - timedelta(minutes=15)))), after(yes="0.95", no="0.08"), after(five=signal("NaN")), after(five=signal(side="up"))):
        with pytest.raises(Review):
            ask(q)


def test_too_little_money_and_no_offers():
    assert "cash" in ask(after(), "gap200_pct5", cash="15")[1]
    assert ask(after(), "gap200_pct5", cash="0")[0] is None and ask(after(), cash="-3")[0] is None
    assert "for sale" in ask(after(size="0.5"))[1]


def test_one_order_per_round_held_to_the_result(desk):
    start(desk)
    at(desk, -2, five=None)
    desk.step()
    assert not desk.client.sent and "five minutes" in desk.statuses[1]
    at(desk, .6)
    desk.step()
    sent = desk.client.sent[0]
    assert (sent["side"], sent["count"], sent["price"], sent["time_in_force"], sent["reduce_only"]) == ("bid", "10.00", "0.9200", "immediate_or_cancel", False)
    assert D(desk.slots[1]["pending"]["reserve"]) <= 10
    fill(desk, 10, "9.20", ".05")
    desk.client.expected = D(10)
    at(desk, 2, yes="0.99", no="0.005")
    desk.step()
    assert len(desk.client.sent) == 1 and "Holding" in desk.statuses[1]
    desk.clock = lambda: OPEN + timedelta(minutes=16)
    desk.client.payout = D(10)
    desk.step()
    assert D(desk.slots[1]["cash"]) == D("100.75") and desk.slots[1]["running"] and not desk.slots[1]["position"]


def test_an_order_that_bought_nothing_is_not_repeated(desk):
    start(desk)
    at(desk, 1)
    desk.step()
    fill(desk, 0, 0, 0)
    at(desk, 3)
    desk.step()
    assert len(desk.client.sent) == 1 and "done" in desk.statuses[1]


def test_the_next_round_uses_the_money_that_is_left(desk):
    start(desk, key="gap200_pct50", cash="40")
    state = desk.slots[1]
    desk.save(dict(state, cash="20", net="-20"), None)
    at(desk, 1)
    desk.step()
    assert desk.client.sent[0]["count"] == "10.00"


def test_the_last_look_uses_the_newest_offers_and_the_clock(desk):
    start(desk)
    at(desk, 1)

    def moved(ticker, expected):
        desk.feed.write_text(json.dumps(after(1.4, no="0.03")))
        desk.clock = lambda: CUTOFF + timedelta(seconds=1.5)
    desk.client.check_position = moved
    desk.step()
    assert desk.client.sent[0]["price"] == "0.9700" and D(desk.slots[1]["pending"]["reserve"]) <= 10
    # Too slow. Nothing leaves after the five seconds.
    start(desk, 2, "gap150_pct10")
    fill(desk, 0, 0, 0)
    at(desk, 4.8)

    def slow(ticker, expected):
        desk.feed.write_text(json.dumps(after(5.2)))
        desk.clock = lambda: CUTOFF + timedelta(seconds=5.2)
    desk.client.check_position = slow
    desk.step()
    assert len(desk.client.sent) == 1


def test_the_last_look_checks_the_side_and_the_round_limit_again(desk):
    start(desk)
    desk.control("cap", cap=D("9.40"))
    at(desk, 1, no="0.50", yes="0.40")
    desk.client.check_position = lambda *a: desk.feed.write_text(json.dumps(after(1, no="0.02")))
    desk.step()
    assert not desk.client.sent and "limit" in desk.statuses[1]
    desk.control("cap", cap=None)
    desk.client.check_position = lambda *a: desk.feed.write_text(json.dumps(after(1, five=signal(side="no"))))
    at(desk, 1)
    desk.step()
    assert not desk.client.sent


def test_four_slots_buy_the_same_side_in_one_window(desk):
    for slot, key in enumerate(("gap150_pct5", "gap200_pct10", "gap200_pct25", "gap150_pct50"), 1):
        start(desk, slot, key)
    at(desk, 1)
    for n in (5, 10, 27, 54):
        desk.step()
        assert D(desk.client.sent[-1]["count"]) == n
        desk.step() if desk.client.result else None
        fill(desk, n, D(n) * D(".92"), ".05")
        desk.client.expected += n
    assert len(desk.client.sent) == 4 and {p["side"] for p in desk.positions(TICKER).values()} == {"yes"}


def test_a_five_minute_slot_never_buys_against_another_slot(desk):
    desk.client.available = D(1000)
    desk.control("start", slot=2, recipe="settle", budget="100", quantity=10)
    held = dict(desk.slots[2], position=dict(ticker=TICKER, side="no", qty="10", cost="9.25", proceeds="0", at=utc_iso(CUTOFF), close=quote()["close"]), cash="90.75")
    desk.save(held, None)
    start(desk)
    at(desk, 1)
    desk.step()
    assert not desk.client.sent and "Opposite" in desk.statuses[1]


# The reader decides which side is ahead from what the recorder had saved by the cutoff.

def database(root):
    (root / "state").mkdir()
    db = sqlite3.connect(root / "state/kalshi_lab.sqlite3", isolation_level=None)
    db.execute("create table markets(ticker, floor_strike_text, strike_type)")
    db.execute("insert into markets values(?,?,?)", (TICKER, "97000", "greater_or_equal"))
    db.execute("create table brti_observations(id integer primary key,index_id,channel,source_ts_ms,received_at_utc,value,avg_60s_value,avg_60s_window_size,raw_json)")
    return db


def tick(db, seconds, value, delay=.3):
    moment = CUTOFF + timedelta(seconds=seconds)
    stamp = int(moment.timestamp() * 1000)
    raw = json.dumps(dict(type="cfbenchmarks_value", msg=dict(index_id="BRTI", data=json.dumps(dict(time=stamp, value=str(value))))))
    db.execute("insert into brti_observations(index_id,channel,source_ts_ms,received_at_utc,value,raw_json) values('BRTI','cfbenchmarks_value',?,?,?,?)",
               (stamp, utc_iso(moment + timedelta(seconds=delay)), str(value), raw))


@pytest.fixture
def live(tmp_path):
    db = database(tmp_path)
    current = LiveRound(dict(Fake().market(TICKER), ticker=TICKER), OPEN)
    current.learn(db, lambda: CUTOFF - timedelta(seconds=1))
    yield current, db, tmp_path
    db.close()


def test_the_reader_uses_the_newest_price_known_at_the_cutoff(live):
    current, db, root = live
    tick(db, -2, 97100)
    tick(db, -1, 97210.5)
    current.decide(db, root, CUTOFF)
    current.decide(db, root, CUTOFF + timedelta(seconds=.2))
    assert current.five is None, "a price that arrived in time may still be on its way to the disk"
    tick(db, 0, 96000)  # Received after the cutoff. It proves the earlier ones are saved, and never counts itself.
    current.decide(db, root, CUTOFF + timedelta(seconds=.4))
    assert current.five == dict(cutoff=utc_iso(CUTOFF), side="yes", gap="210.5", price="97210.5", strike="97000")
    tick(db, -1, 99999, .2)
    current.decide(db, root, CUTOFF + timedelta(seconds=2))
    assert current.five["price"] == "97210.5"


def test_the_reader_decides_without_a_later_price_after_a_moment(live):
    current, db, root = live
    tick(db, -1, 96700)
    current.decide(db, root, CUTOFF + timedelta(seconds=1.4))
    assert current.five is None
    current.decide(db, root, CUTOFF + timedelta(seconds=1.6))
    assert current.five["side"] == "no" and current.five["gap"] == "300"


@pytest.mark.parametrize("setup,reason", [(lambda c, db: None, "brti"), (lambda c, db: tick(db, -3.5, 97500, .1), "brti"),
                                          (lambda c, db: (tick(db, -1, 97500), setattr(c, "strike", None)), "strike"),
                                          (lambda c, db: (tick(db, -1, 97500), setattr(c, "strike", (D(97000), "less"))), "strike")])
def test_a_price_nobody_can_trust_gives_a_reason_and_no_side(live, setup, reason):
    current, db, root = live
    setup(current, db)
    current.decide(db, root, CUTOFF + timedelta(seconds=2))
    assert current.five == dict(cutoff=utc_iso(CUTOFF), reason=reason)


def test_a_price_to_beat_learned_after_the_cutoff_never_counts(live):
    _, db, root = live
    late = LiveRound(dict(Fake().market(TICKER), ticker=TICKER), CUTOFF)
    late.learn(db, lambda: CUTOFF + timedelta(seconds=.1))
    tick(db, -1, 97500)
    late.decide(db, root, CUTOFF + timedelta(seconds=2))
    assert late.five["reason"] == "strike"


def test_a_busy_database_is_tried_again(live):
    current, db, root = live
    tick(db, -1, 97500)
    (root / "state/kalshi_lab.sqlite3").rename(root / "state/away")
    current.decide(db, root, CUTOFF + timedelta(seconds=2))
    assert current.five is None
    (root / "state/away").rename(root / "state/kalshi_lab.sqlite3")
    current.decide(db, root, CUTOFF + timedelta(seconds=2.1))
    assert current.five["side"] == "yes"


def test_the_signal_travels_with_every_later_quote(live):
    current, db, root = live
    tick(db, -1, 97500)

    def frame(seconds, seq):
        ts = CUTOFF + timedelta(seconds=seconds)
        return current.consume(dict(session_id="t", received_at_utc=utc_iso(ts), batch_eval_boundary=True, l2_clear_gen=1, ticker_active=True, eval_fee_confirmed=True,
                                    eval_fee_multiplier="1", ws_message=dict(type="orderbook_snapshot", sid=1, seq=seq, sending_ts_ms=int(ts.timestamp() * 1000),
                                                                             msg=dict(market_ticker=TICKER, yes_dollars_fp=[[".90", "500"]], no_dollars_fp=[[".08", "500"]]))), ts)
    assert frame(-1, 1)["five"] is None
    current.decide(db, root, CUTOFF + timedelta(seconds=2))
    q = frame(2.1, 2)
    assert q["features"] is None and ask(q)[0] == ("yes", D("0.92"), 10)


def test_practice_results_include_the_five_minute_recipes(tmp_path):
    (tmp_path / "favorites").mkdir()
    row = dict(key="gap200_pct10", start="100.0000", net="4.5800", settled=11, wins=10)
    (tmp_path / "favorites/forward.json").write_text(json.dumps(dict(mode="forward", boundary=utc_iso(OPEN), at=utc_iso(OPEN + timedelta(hours=30)), recipes=[row])))
    assert scores(tmp_path)["gap200_pct10"] == dict(as_of=utc_iso(OPEN + timedelta(hours=30)), start="100.0000", net="4.5800", wins=10, trades=11, days=2)
    (tmp_path / "favorites/forward.json").write_text(json.dumps(dict(mode="history", boundary=None, at=utc_iso(OPEN), recipes=[row])))
    assert "gap200_pct10" not in scores(tmp_path)


def test_the_page_uses_papers_names_and_groups(desk):
    from apex_live.login import issue
    from apex_live.web import create_app
    client = create_app(desk).test_client()
    client.get("/signin", base_url=BASE)
    with client.session_transaction(base_url=BASE) as sess:
        csrf = sess["csrf"]
    client.post("/signin", base_url=BASE, data=dict(csrf=csrf, code=issue(desk.home)), headers={"Origin": BASE})
    start(desk, 1, "gap200_pct25")
    page = client.get("/", base_url=BASE).get_data(as_text=True)
    assert page.count("<option ") == 3 * len(ALL)
    for key in ALL:
        assert page.count(f">{words.name(key)}") >= 3, key
    for title in ("Five-minute favorites", *dict(words.GROUPS).values(), "Practice only"):
        assert page.count(f'<optgroup label="{title}">') == 3
    assert "Up to 25% of its cash" in page and "·  3% goal" not in page
