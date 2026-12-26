"""The five-minute recipes on synthetic prices and a synthetic exchange. No real orders."""

from datetime import timedelta
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import sqlite3
from threading import Thread
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx
import pytest

from apex_live.desk import Desk
from apex_live.exchange import Exchange, Expired, within
from apex_live.reader import LiveRound, scores
from apex_live.recipes import FAVORITES, POOR, QUIET, RECIPES, SELLS, VALUE, describe, five_minute, least_cash, share_cost, shortfall
from apex_live.tests.test_desk import BASE, Fake, OPEN, TICKER, fill, quote
from kalshi_btc_lab.economics import OrderFeeAccumulator, net_buy_cost
from kalshi_btc_lab.favorites.execution import order_for
from kalshi_btc_lab.favorites.recipes import KEYS
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.site import everything, words
from kalshi_btc_lab.site.words import CATALOG
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.value.recipes import KEYS as PAPER_VALUE

CUTOFF = OPEN + timedelta(minutes=10)
EARLY = CUTOFF - timedelta(hours=1)


def signal(gap="260.5", side="yes"):
    return dict(cutoff=utc_iso(CUTOFF), price=str(97000 + D(gap) * (1 if side == "yes" else -1)), strike="97000", kind="greater_or_equal")


def after(seconds=1, *, five=signal(), yes="0.90", no="0.08", size="500"):
    """A quote after the cutoff. Up is offered at 1 minus the best Down bid."""
    q = quote(CUTOFF + timedelta(seconds=seconds))
    q.update(entry=None, features=None, bids={"yes": [[yes, size]], "no": [[no, size]]})
    return dict(q, five=five) if five else q


def ask(q, key="gap250_pct10", now=None, *, since=EARLY, cash="100", most=100):
    return five_minute(q, RECIPES[key], now or parse_utc(q["stamp"]), since, D(cash), most)


@pytest.fixture
def desk(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(after()))
    desk = Desk(tmp_path, path, Fake(), lambda: CUTOFF - timedelta(minutes=1))
    path.write_text(json.dumps(quote(CUTOFF - timedelta(minutes=1))))
    yield desk
    desk.db.close()


def start(desk, slot=1, key="gap250_pct10", cash="100", most=100):
    desk.client.available = D(1000)
    desk.control("start", slot=slot, recipe=key, budget=cash, quantity=most)


def at(desk, seconds, **more):
    desk.clock = lambda: CUTOFF + timedelta(seconds=seconds)
    desk.feed.write_text(json.dumps(after(seconds, **more)))


def test_live_has_exactly_the_recipes_of_the_paper_app():
    """The list on Paper's Everything page is the one to match."""
    listed = ["hold", "later_hold", "settle", "no_stop", *KEYS, *PAPER_VALUE]
    assert sorted(RECIPES) == sorted(listed) and len(RECIPES) == 33 == len(QUIET) + len(FAVORITES) + len(VALUE)
    assert FAVORITES is KEYS and VALUE is PAPER_VALUE and set(QUIET) == set(CATALOG)
    assert set(everything.KINDS) == set(FAVORITES) | set(VALUE)
    # One recipe sells early. All the others wait for the result.
    assert set(SELLS) == {"no_stop"}
    text = describe(RECIPES["gap300_pct25"])
    assert "5 minutes left" in text and "$300" in text and "25%" in text and "no early sale" in text
    assert describe(RECIPES["no_stop"]) == "Minutes 3–14 · 90.5–95.8¢ · +3% goal · No loss limit · Sell after 5 min or with 15s left"


@pytest.mark.parametrize("percent", (5, 10, 25, 50, 100))
@pytest.mark.parametrize("asks", [[("0.92", "500")], [("0.92", "3"), ("0.93", "4.5"), ("0.97", "80")], [("0.99", "30")], [("0.52", "2"), ("0.60", "700")]])
def test_the_order_is_the_one_paper_would_send_up_to_a_hundred(percent, asks):
    q = after()
    q["bids"] = {"yes": [["0.01", "5"]], "no": [[str(1 - D(p)), n] for p, n in asks]}
    order, why = ask(q, f"gap250_pct{percent}", cash="90")
    paper, _ = order_for([(D(p), D(n)) for p, n in asks], D(90) * percent / 100, D(1))
    wanted = min(paper[0], 100)
    assert why is None and order[0] == "yes" and wanted - 1 <= order[2] <= wanted
    assert order[1] == paper[1] or wanted < paper[0] and order[1] < paper[1]
    assert net_buy_cost(order[1], order[2]) < share_cost(order[1], order[2]) <= D(90) * percent / 100
    # The slot's own limit wins, at the lowest price that fills it.
    capped, _ = ask(q, f"gap250_pct{percent}", cash="90", most=2)
    assert capped[2] == min(2, order[2]) and capped[1] <= order[1]


@pytest.mark.parametrize("percent", (5, 10, 25, 50, 100))
def test_the_least_cash_buys_one_contract_at_the_lowest_price_there_is(percent):
    """These recipes name no lowest price. So the desk refuses only what can never buy, and names no amount that would do."""
    q, key = after(), f"gap250_pct{percent}"
    q["bids"], need = {"yes": [], "no": [["0.999", "500"]]}, least_cash(key)
    assert ask(q, key, cash=need) == (("yes", D(".001"), 1), None) and shortfall(key, 100, need) is None
    less = need - D(".0001")
    assert ask(q, key, cash=less) == (None, POOR)
    assert shortfall(key, 100, less) == dict(have=less, need=None, quantity=None, fits=0, share=D(percent) / 100)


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


@pytest.mark.parametrize("five,words_", [(None, "Checking"), (signal("249.99"), "too close"), (dict(cutoff=utc_iso(CUTOFF), reason="brti"), "fresh Bitcoin price"),
                                         (dict(cutoff=utc_iso(CUTOFF), reason="strike"), "price to beat"), (signal("0"), "too close")])
def test_no_signal_never_buys_and_says_why(five, words_):
    order, why = ask(after(five=five))
    assert order is None and words_ in why
    if five:
        assert ask(after(300, five=five))[1] == why, "the reason stays until the round ends"


def test_exactly_at_the_gap_counts():
    assert ask(after(five=signal("250")))[0] and not ask(after(five=signal("250")), "gap300_pct10")[0]


def test_a_signal_from_another_round_or_a_broken_book_stops_for_review():
    from apex_live.exchange import Review
    for q in (after(five=dict(signal(), cutoff=utc_iso(CUTOFF - timedelta(minutes=15)))), after(yes="0.95", no="0.08"), after(five=dict(signal(), price="NaN")), after(five=dict(signal(), price="0")), after(five=dict(signal(), kind="less"))):
        with pytest.raises(Review):
            ask(q)


def test_too_little_money_and_no_offers():
    assert "cash" in ask(after(), "gap250_pct5", cash="15")[1]
    assert ask(after(), "gap250_pct5", cash="0")[0] is None and ask(after(), cash="-3")[0] is None
    # More can be offered within the five seconds, so this is not a skip yet.
    assert ask(after(size="0.5"))[1] == "Waiting for enough contracts for sale."


@pytest.mark.parametrize("price", ("0.991", "0.93", "0.6", "0.5", "0.013"))
def test_even_a_fill_in_hundredths_stays_inside_the_share(price):
    fees, spent = OrderFeeAccumulator(), D(0)
    for _ in range(300):
        spent -= fees.apply_fill(side_action="buy", price=D(price), contracts=D("0.01")).cash_delta
    assert net_buy_cost(D(price), 3) <= spent <= share_cost(D(price), D(3)) <= net_buy_cost(D(price), 3) + D("0.0304")


def test_the_side_and_the_distance_always_come_from_the_two_prices():
    lying = dict(signal("20"), side="yes", gap="250")
    assert "too close" in ask(after(five=lying))[1]


def test_an_offer_between_the_allowed_prices_never_counts():
    q = after()
    q["bids"] = {"yes": [["0.01", "5"]], "no": [["0.405", "99"], ["0.40", "1"]]}
    assert ask(q) == (None, "Waiting for a fresh price.")
    # One the order would not reach does no harm.
    q["bids"]["no"] = [["0.40", "500"], ["0.395", "5"]]
    assert ask(q)[0][1] == D("0.60")


def test_only_standard_rounds_are_traded():
    q = after()
    minute = timedelta(minutes=1)
    q.update(open=utc_iso(OPEN + minute), close=utc_iso(OPEN + 16 * minute))
    assert "standard" in ask(q, now=CUTOFF + minute + timedelta(seconds=1))[1]


def test_a_restart_or_a_late_payout_after_the_mark_waits_for_the_next_round(desk):
    start(desk, key="gap250_pct50")
    at(desk, 1)
    restored = Desk(desk.home, desk.feed, desk.client, desk.clock)
    restored.step()
    assert not desk.client.sent and "Not ready" in restored.statuses[1] and restored.slots[1]["running"]
    restored.db.close()
    # The last round pays out just after the mark. Its money must not enlarge this purchase.
    before = OPEN - timedelta(minutes=15)
    last = dict(ticker=TICKER.replace("-15", "-00"), side="yes", qty="100", cost="90", proceeds="0", at=utc_iso(before), close=utc_iso(OPEN))
    desk.save(dict(desk.slots[1], cash="10", position=last), None)
    desk.client.payout = D(100)
    desk.step()
    assert D(desk.slots[1]["cash"]) == 110 and not desk.slots[1]["position"]
    at(desk, 2)
    desk.step()
    assert not desk.client.sent and "Not ready" in desk.statuses[1]


def test_money_released_after_the_mark_by_an_unfilled_order_waits_too(desk):
    start(desk, key="gap250_pct100")
    before = OPEN - timedelta(minutes=15)
    old = dict(payload=dict(ticker=TICKER.replace("-15", "-00"), client_order_id="old", count="100.00", reduce_only=False), outcome="yes", limit=".92",
               reason="buy", close=utc_iso(OPEN), at=utc_iso(before), order_id="old", reserve="93.5252")
    desk.save(dict(desk.slots[1], pending=old, last_market=old["payload"]["ticker"]), None)
    at(desk, 1)
    fill(desk, 0, 0, 0)
    assert not desk.slots[1]["pending"]
    at(desk, 2)
    desk.step()
    assert not desk.client.sent and "Not ready" in desk.statuses[1]


def test_nothing_is_sent_when_saving_the_order_used_up_the_time(desk):
    start(desk)
    at(desk, 4.9)
    save = desk.save

    def slow(state, event):
        save(state, event)
        if event and event["action"] == "Sending order":
            desk.clock = lambda: CUTOFF + timedelta(seconds=5.05)
    desk.save = slow
    desk.step()
    state = desk.slots[1]
    assert not desk.client.sent and state["running"] and not state["pending"] and "passed" in desk.statuses[1]
    actions = [h["action"] for h in desk.view()["history"]]
    assert actions[:2] == ["Ran out of time. Nothing was sent.", "Sending order"]


@pytest.mark.parametrize("change", [dict(floor_strike=97050.5), dict(floor_strike=None), dict(strike_type="less")])
def test_kalshis_own_record_must_show_the_same_price_to_beat(desk, change):
    start(desk)
    at(desk, 1)
    market = desk.client.market
    desk.client.market = lambda ticker: dict(market(ticker), **change)
    desk.step()
    assert not desk.client.sent and "another price to beat" in desk.statuses[1] and desk.slots[1]["running"]


def kalshi(desk, answer):
    """The real exchange code on made-up answers. `answer(path)` can move the clock or fail first."""
    raw = ed25519.Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    seen, market = [], desk.client.market(TICKER)

    def handle(request):
        path = request.url.path.replace("/trade-api/v2", "")
        seen.append((path, request.extensions["timeout"]))
        answer(path)
        body = {"/series/KXBTC15M": dict(series=dict(ticker="KXBTC15M", exchange_index=0, fee_type="quadratic", fee_multiplier=1)),
                "/portfolio/balance": dict(balance_dollars="1000"), "/markets/" + TICKER: dict(market=dict(market, ticker=TICKER, status="active")),
                "/portfolio/positions": dict(market_positions=[]), "/portfolio/orders": dict(orders=[]),
                "/portfolio/events/orders": dict(order_id="A1", remaining_count="0.00")}
        return httpx.Response(200, json=json.loads(json.dumps(body[path], default=str)))
    desk.client = Exchange("synthetic", raw, transport=httpx.MockTransport(handle))
    return seen


CHECKS = ["/series/KXBTC15M", "/portfolio/balance", "/markets/" + TICKER, "/portfolio/positions", "/portfolio/orders"]


@pytest.mark.parametrize("slow", range(5))
def test_a_slow_account_check_ends_at_the_deadline_so_sales_can_go(desk, slow):
    start(desk)
    at(desk, 4.5)
    seen = kalshi(desk, lambda path: path == CHECKS[slow] and at(desk, 5.2))
    desk.step()
    assert [path for path, _ in seen] == CHECKS[:slow + 1] and "passed" in desk.statuses[1]
    assert all(t["read"] <= .5 and t["connect"] <= .5 for _, t in seen)
    assert desk.slots[1]["running"] and not desk.slots[1]["pending"] and not desk.slots[1]["last_market"]


def test_a_request_that_times_out_at_the_deadline_is_only_a_missed_round(desk):
    start(desk)
    at(desk, 4.5)

    def answer(path):
        at(desk, 5.1)
        raise httpx.ReadTimeout("simulated")
    kalshi(desk, answer)
    desk.step()
    assert "passed" in desk.statuses[1] and desk.slots[1]["running"]


@pytest.mark.parametrize("trouble", ("signing", "connecting", "prices", "old offers"))
def test_an_order_that_did_not_leave_in_time_is_never_looked_up(desk, trouble):
    start(desk)
    at(desk, 4.5)

    def answer(path):
        if path == "/portfolio/events/orders":
            at(desk, 5.01)
            raise httpx.ConnectTimeout("simulated")
    seen = kalshi(desk, answer)
    save, key = desk.save, desk.client.key

    class Slow:
        def sign(self, message):
            if b"POST" in message:
                at(desk, 5.01)
            return key.sign(message)

    def gap(state, event):
        save(state, event)
        if event and event["action"] == "Sending order":
            desk.feed.write_text(json.dumps({"gap": True}))
            if trouble == "old offers":
                # New offers arrive while the order is saved. They must not vouch for the ones that set its price.
                at(desk, 4.95)
    if trouble == "signing":
        desk.client.key = Slow()
    if trouble in ("prices", "old offers"):
        desk.save = gap
    if trouble == "old offers":
        desk.feed.write_text(json.dumps(after(3.4)))
    desk.step()
    state = desk.slots[1]
    assert ("/portfolio/events/orders" in [path for path, _ in seen]) == (trouble == "connecting")
    assert state["running"] and not state["pending"] and state["last_market"] == TICKER
    assert desk.view()["history"][0]["action"] == "Ran out of time. Nothing was sent."


@pytest.mark.parametrize("left,leaves", [((.1, .05), True), ((.1, 0), False)])
def test_the_clock_is_read_again_after_connecting(desk, monkeypatch, left, leaves):
    """A real connection on this machine. The time can run out between the first check and the first byte."""
    got = []

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(201)
            self.end_headers()
            self.wfile.write(b'{"order_id": "A1"}')

        def log_message(self, *args):
            pass
    kalshi(desk, lambda path: None)
    desk.client.http = httpx.Client(timeout=3, trust_env=False)
    times, order = iter(left), dict(ticker=TICKER, time_in_force="immediate_or_cancel")
    with HTTPServer(("127.0.0.1", 0), Server) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr("apex_live.exchange.ORIGIN", f"http://127.0.0.1:{server.server_port}")
        with within(lambda: next(times)):
            if leaves:
                assert desk.client.submit(order) == {"order_id": "A1"}
            else:
                with pytest.raises(Expired):
                    desk.client.submit(order)
        # Without a deadline nothing is checked, as for every other recipe.
        assert desk.client.submit(order) and len(got) == 1 + leaves
        server.shutdown()


def test_an_order_that_left_in_time_keeps_the_full_time_for_its_answer(desk):
    start(desk)
    at(desk, 4.5)
    seen = kalshi(desk, lambda path: None)
    desk.step()
    path, timeout = seen[-1]
    assert path == "/portfolio/events/orders" and timeout["connect"] <= .5 and timeout["read"] == 3
    assert desk.slots[1]["pending"]["order_id"] == "A1"


def test_an_order_without_an_answer_stays_pending_because_it_may_be_filled(desk):
    start(desk)
    at(desk, 4.5)

    def answer(path):
        if path == "/portfolio/events/orders":
            at(desk, 7.5)
            raise httpx.ReadTimeout("simulated")
    kalshi(desk, answer)
    desk.tick()
    assert desk.slots[1]["pending"] and desk.slots[1]["running"] and "No repeat order" in desk.statuses[1]


def test_other_recipes_and_other_threads_have_no_deadline(desk):
    seen = kalshi(desk, lambda path: None)
    with within(lambda: 0):
        with pytest.raises(Expired):
            desk.client.balance()
        other = Thread(target=desk.client.balance)
        other.start()
        other.join()
    assert len(seen) == 2 and all(t["read"] == t["connect"] == 3 for _, t in seen)


def test_four_slots_with_real_waiting_times(desk, monkeypatch):
    """Every request takes 80 ms and the worker looks every 150 ms, as measured on the server."""
    for slot, key in enumerate(("gap150_pct5", "gap250_pct10", "gap250_pct25", "gap250_pct50"), 1):
        start(desk, slot, key)
    moment = [CUTOFF + timedelta(seconds=.6)]
    desk.clock = lambda: moment[0]
    monkeypatch.setattr("apex_live.desk.time", SimpleNamespace(monotonic=lambda: moment[0].timestamp()))
    times = []

    def wait(requests=1):
        moment[0] += timedelta(milliseconds=80 * requests)
        desk.feed.write_text(json.dumps(after((moment[0] - CUTOFF).total_seconds() - .05)))
    real, market, submit = desk.client.available, desk.client.market, desk.client.submit
    desk.client.balance = lambda: (wait(2), real)[1]
    desk.client.market = lambda ticker: (wait(), market(ticker))[1]
    desk.client.check_position = lambda *a: wait(2)

    def send(payload):
        times.append((moment[0] - CUTOFF).total_seconds())
        wait()
        return submit(payload)

    def resolve(pending):
        wait(2)
        n = D(pending["payload"]["count"])
        return dict(qty=str(n), gross=str(n * D(".92")), fees="0.05", order_id="synthetic")
    desk.client.submit, desk.client.resolve = send, resolve
    while moment[0] < CUTOFF + timedelta(seconds=8):
        moment[0] += timedelta(milliseconds=150)
        desk.feed.write_text(json.dumps(after((moment[0] - CUTOFF).total_seconds() - .05)))
        desk.tick()
    print("Orders left after", times)
    assert len(times) == 4 and times == sorted(times) and times[-1] < 5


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
    start(desk, key="gap250_pct50", cash="40")
    state = desk.slots[1]
    desk.save(dict(state, cash="20", net="-20"), None)
    at(desk, 1)
    desk.step()
    assert desk.client.sent[0]["count"] == "10.00"


def test_the_last_look_uses_the_newest_offers_and_the_clock(desk):
    start(desk)
    start(desk, 2, "gap150_pct10")
    at(desk, 1)

    def moved(ticker, expected):
        desk.feed.write_text(json.dumps(after(1.4, no="0.03")))
        desk.clock = lambda: CUTOFF + timedelta(seconds=1.5)
    desk.client.check_position = moved
    desk.step()
    assert desk.client.sent[0]["price"] == "0.9700" and D(desk.slots[1]["pending"]["reserve"]) <= 10
    # Too slow. Nothing leaves after the five seconds.
    fill(desk, 0, 0, 0)
    at(desk, 4.8)
    looks = []

    def slow(ticker, expected):
        looks.append(ticker)
        desk.feed.write_text(json.dumps(after(5.2)))
        desk.clock = lambda: CUTOFF + timedelta(seconds=5.2)
    desk.client.check_position = slow
    desk.step()
    assert looks and len(desk.client.sent) == 1


def test_the_last_look_checks_the_side_and_the_round_limit_again(desk):
    start(desk)
    looks = []
    desk.control("cap", cap=D("9.60"))
    at(desk, 1, no="0.50", yes="0.40")
    desk.client.check_position = lambda *a: looks.append(a) or desk.feed.write_text(json.dumps(after(1, no="0.02")))
    desk.step()
    assert len(looks) == 1 and not desk.client.sent and "limit" in desk.statuses[1]
    desk.control("cap", cap=None)
    desk.client.check_position = lambda *a: looks.append(a) or desk.feed.write_text(json.dumps(after(1, five=signal(side="no"))))
    at(desk, 1)
    desk.step()
    assert len(looks) == 2 and not desk.client.sent


def test_four_slots_buy_the_same_side_in_one_window(desk):
    for slot, key in enumerate(("gap150_pct5", "gap250_pct10", "gap250_pct25", "gap250_pct50"), 1):
        start(desk, slot, key)
    at(desk, 1)
    for n in (5, 10, 26, 53):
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
    current.decide(root, CUTOFF)
    current.decide(root, CUTOFF + timedelta(seconds=.2))
    assert current.five is None, "a price that arrived in time may still be on its way to the disk"
    current.decide(root, CUTOFF + timedelta(seconds=1.6))
    assert current.five is None, "however long that takes"
    tick(db, 0, 96000)  # Received after the cutoff. It proves the earlier ones are saved, and never counts itself.
    assert current.decide(root, CUTOFF + timedelta(seconds=1.7)) is True
    assert current.five == dict(cutoff=utc_iso(CUTOFF), price="97210.5", strike="97000", kind="greater_or_equal")
    tick(db, -1, 99999, .2)
    assert current.decide(root, CUTOFF + timedelta(seconds=2)) is False
    assert current.five["price"] == "97210.5"


def test_the_reader_never_decides_without_proof_or_after_the_deadline(live):
    current, db, root = live
    tick(db, -1, 96700)
    current.decide(root, CUTOFF + timedelta(seconds=4.9))
    assert current.five is None
    tick(db, 1, 96700)
    current.decide(root, CUTOFF + timedelta(seconds=5.1))
    assert current.five is None
    assert ask(after(5.2, five=None)) == (None, "No Bitcoin reading was ready with five minutes left. Skipped this round.")


@pytest.mark.parametrize("stamp", ("yesterday", "9999", "", 7))
def test_a_damaged_time_never_stops_the_reader(live, stamp):
    current, db, root = live
    tick(db, -1, 97500)
    damaged = "insert into brti_observations(index_id,channel,source_ts_ms,received_at_utc,value,raw_json) values('BRTI','cfbenchmarks_value',1,?,'x','{')"
    db.execute(damaged, (stamp,))
    # A sound price dated tomorrow, or damage just after the mark, proves nothing either.
    tick(db, 86400, 97500)
    db.execute(damaged, (utc_iso(CUTOFF + timedelta(seconds=.5)),))
    assert current.decide(root, CUTOFF + timedelta(seconds=1)) is False and current.five is None


@pytest.mark.parametrize("setup,reason", [(lambda c, db: None, "brti"), (lambda c, db: tick(db, -3.5, 97500, .1), "brti"),
                                          (lambda c, db: (tick(db, -1, 97500), setattr(c, "strike", None)), "strike"),
                                          (lambda c, db: (tick(db, -1, 97500), setattr(c, "strike", (D(97000), "less"))), "strike")])
def test_a_price_nobody_can_trust_gives_a_reason_and_no_side(live, setup, reason):
    current, db, root = live
    setup(current, db)
    tick(db, 1, 90000)
    current.decide(root, CUTOFF + timedelta(seconds=2))
    assert current.five == dict(cutoff=utc_iso(CUTOFF), reason=reason)


def test_a_price_to_beat_learned_after_the_cutoff_never_counts(live):
    _, db, root = live
    late = LiveRound(dict(Fake().market(TICKER), ticker=TICKER), CUTOFF)
    late.learn(db, lambda: CUTOFF + timedelta(seconds=.1))
    tick(db, -1, 97500)
    tick(db, 1, 97500)
    late.decide(root, CUTOFF + timedelta(seconds=2))
    assert late.five["reason"] == "strike"


def test_a_busy_database_is_tried_again(live):
    current, db, root = live
    tick(db, -1, 97500)
    tick(db, 1, 90000)
    (root / "state/kalshi_lab.sqlite3").rename(root / "state/away")
    current.decide(root, CUTOFF + timedelta(seconds=2))
    assert current.five is None
    (root / "state/away").rename(root / "state/kalshi_lab.sqlite3")
    current.decide(root, CUTOFF + timedelta(seconds=2.1))
    assert current.five["price"] == "97500"


def test_the_signal_travels_with_every_later_quote(live):
    current, db, root = live
    tick(db, -1, 97500)
    tick(db, 1, 97500)

    def frame(seconds, seq):
        ts = CUTOFF + timedelta(seconds=seconds)
        return current.consume(dict(session_id="t", received_at_utc=utc_iso(ts), batch_eval_boundary=True, l2_clear_gen=1, ticker_active=True, eval_fee_confirmed=True,
                                    eval_fee_multiplier="1", ws_message=dict(type="orderbook_snapshot", sid=1, seq=seq, sending_ts_ms=int(ts.timestamp() * 1000),
                                                                             msg=dict(market_ticker=TICKER, yes_dollars_fp=[[".90", "500"]], no_dollars_fp=[[".08", "500"]]))), ts)
    q = frame(.5, 1)
    assert q["five"] is None
    # The price arrives after the last change of the book. That same book is still for sale.
    assert current.decide(root, CUTOFF + timedelta(seconds=1.4)) and current.quote == dict(q, five=current.five)
    assert ask(current.quote, now=CUTOFF + timedelta(seconds=1.5))[0] == ("yes", D("0.92"), 10)
    q = frame(2.1, 2)
    assert q["features"] is None and ask(q)[0] == ("yes", D("0.92"), 10)
    current.gap(CUTOFF + timedelta(seconds=2.2))
    assert current.quote is None


def test_practice_results_include_the_five_minute_recipes(tmp_path):
    (tmp_path / "favorites").mkdir()
    row = dict(key="gap250_pct10", start="100.0000", net="4.5800", settled=11, wins=10)
    (tmp_path / "favorites/forward.json").write_text(json.dumps(dict(mode="forward", boundary=utc_iso(OPEN), at=utc_iso(OPEN + timedelta(hours=30)), recipes=[row])))
    assert scores(tmp_path)["gap250_pct10"] == dict(as_of=utc_iso(OPEN + timedelta(hours=30)), start="100.0000", net="4.5800", wins=10, trades=11, days=2)
    (tmp_path / "favorites/forward.json").write_text(json.dumps(dict(mode="history", boundary=None, at=utc_iso(OPEN), recipes=[row])))
    assert "gap250_pct10" not in scores(tmp_path)


def test_the_page_uses_papers_names(desk):
    from apex_live.login import issue
    from apex_live.web import create_app
    client = create_app(desk).test_client()
    client.get("/signin", base_url=BASE)
    with client.session_transaction(base_url=BASE) as sess:
        csrf = sess["csrf"]
    client.post("/signin", base_url=BASE, data=dict(csrf=csrf, code=issue(desk.home)), headers={"Origin": BASE})
    start(desk, 1, "gap250_pct25")
    page = client.get("/", base_url=BASE).get_data(as_text=True)
    assert page.count("<option ") == 3 * len(RECIPES)
    for key in RECIPES:
        assert page.count(f">{words.name(key)}") >= 3, key
    for title in ("Cheap leaders", "Five-minute favorites", "When prices are calm"):
        assert page.count(f'<optgroup label="{title}">') == 3
    assert "Up to 25% of its cash" in page and "Removed recipe" not in page and "Choose a recipe" not in page


def test_a_price_that_rises_during_the_account_check_is_a_missed_chance(desk):
    start(desk, cash="10")
    at(desk, 1)
    market = desk.client.market

    def dearer(ticker):
        at(desk, 2, no="0.01")
        return market(ticker)

    desk.client.market = dearer
    desk.step()
    assert not desk.client.sent and desk.view()["slots"][0]["skipped"]["reason"] == "Not enough slot cash for one contract."
    at(desk, 200)
    desk.step()
    assert "passed" in desk.statuses[1] and desk.view()["slots"][0]["skipped"]
