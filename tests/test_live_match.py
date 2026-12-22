"""The same prices through Live's reader and desk, and through a recipe test. Both must make the same buys.

This file imports Live directly, so a missing Live fails the run instead of quietly skipping the check. Live's own code
is only read. Its exchange is a stand-in that fills orders from the same made-up prices.
"""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json

import pytest

from apex_live import desk as live_desk
from apex_live.desk import Desk
from apex_live.reader import LiveRound
from apex_live.recipes import RECIPES as LIVE
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES, net_buy_cost, walk_book_to_buy, walk_book_to_sell
from kalshi_btc_lab.recipe_tests import plan as rules
from kalshi_btc_lab.recipe_tests.engine import Game, Test
from kalshi_btc_lab.time_utils import utc_iso

from test_quiet_trials import MARKET, OPEN, snapshot


class Exchange:
    """Fills an order at once from the newest book, the way an immediate order would."""
    key_id = "synthetic"

    def __init__(self, feed):
        self.feed, self.sent, self.fills, self.checking = feed, [], {}, None

    def balance(self):
        return D(100000)

    def market(self, ticker):
        if self.checking:  # The price can move while Live checks the account.
            self.checking()
        return dict(open_time=MARKET["open_time"], close_time=MARKET["close_time"], price_ranges=DEFAULT_TAPERED_PRICE_RANGES)

    def check_position(self, *_):
        pass

    def _remaining_fills(self, *_):
        return D(0)

    def submit(self, payload):
        quote = json.loads(self.feed.read_text())
        sale, size = payload["reduce_only"], D(payload["count"])
        side = "yes" if (payload["side"] == "bid") != sale else "no"
        price = D(payload["price"]) if side == "yes" else 1 - D(payload["price"])
        if sale:
            walk = walk_book_to_sell([(D(str(p)), D(str(n))) for p, n in quote["bids"][side] if D(str(p)) >= price], size)
            self.fills[payload["client_order_id"]] = dict(
                qty=str(walk.fillable_qty), gross=str(walk.gross_usd), fees=str(walk.gross_usd - walk.net_cash_usd), order_id="synthetic")
            return dict(remaining_count="0.00", order_id="accepted", client_order_id=payload["client_order_id"])
        asks = sorted((1 - D(str(p)), D(str(n))) for p, n in quote["bids"]["no" if side == "yes" else "yes"])
        walk = walk_book_to_buy([(p, n) for p, n in asks if p <= price], size)
        self.sent.append(dict(side=side, limit=price, size=size))
        got = walk.fillable_qty
        self.fills[payload["client_order_id"]] = dict(
            qty=str(got), gross=str(walk.gross_usd), fees=str(walk.net_cash_usd - walk.gross_usd), order_id="synthetic")
        return dict(remaining_count="0.00", order_id="accepted", client_order_id=payload["client_order_id"])

    def resolve(self, pending):
        return self.fills.get(pending["payload"]["client_order_id"])


class Both:
    def __init__(self, tmp_path, slots, cap):
        self.now = OPEN
        self.feed = tmp_path / "quote.json"
        self.feed.write_text(json.dumps({"gap": True}))
        self.exchange = Exchange(self.feed)
        (tmp_path / "live").mkdir()
        self.desk = Desk(tmp_path / "live", self.feed, self.exchange, lambda: self.now)
        self.reader = LiveRound(MARKET, OPEN)
        (tmp_path / "paper/report").mkdir(parents=True)
        settings = rules.settings(dict(slots=[dict(key=k, cash=c, size=n) for k, c, n in slots], cap=cap, days=1))
        self.test = Test(tmp_path / "paper", rules.freeze(settings, "a" * 24, OPEN - timedelta(minutes=1)), OPEN)
        self.game = Game(MARKET, self.test.slots, started_at=OPEN)
        self.started = False
        self.slots, self.cap = slots, cap

    def close(self):
        self.test.close()
        self.desk.db.close()

    def frame(self, second, delay=0, live=True, **opts):
        frame = snapshot(second, **opts)
        self.now = OPEN + timedelta(seconds=second + delay)
        self.game.consume(frame, self.now)
        quote = self.reader.consume(frame, self.now)
        self.feed.write_text(json.dumps(quote or {"gap": True}, default=str))
        if quote and quote["fee"] == "1" and not self.started:
            self.started = True
            if self.cap:
                self.desk.control("cap", cap=D(self.cap))
            for i, (key, cash, size) in enumerate(self.slots, 1):
                self.desk.control("start", slot=i, recipe=key, budget=cash, quantity=size)
        if live and self.started:
            for _ in range(2 * len(self.slots) + 2):  # Send, then confirm, for every slot.
                self.desk.step()

    def live(self):
        return [(o["side"], o["limit"], o["size"]) for o in self.exchange.sent]

    def paper(self):
        orders = [o for s in self.test.slots for o in s.broker.orders.values() if o.side_action == "buy"]
        orders.sort(key=lambda o: o.submitted_at_utc)
        return [(o.side, D(o.limit_price), D(o.requested_qty)) for o in orders]


@pytest.fixture
def both(tmp_path):
    made = []

    def build(*slots, cap=None):
        made.append(Both(tmp_path, slots, cap))
        return made[-1]
    yield build
    for pair in made:
        pair.close()


def play(pair, start=1, stop=200, step=1, **opts):
    second = start
    while second < stop:
        pair.frame(second, **opts)
        second += step


def money(pair, i=0):
    live, slot = pair.desk.slots[i + 1], pair.test.slots[i]
    return D(live["cash"]), slot.broker.available_cash_usd


def held(pair, i=0):
    live = pair.desk.slots[i + 1]["position"]
    episode = next(iter(pair.test.slots[i].broker.episodes.values()), None)
    return D(live["qty"]) if live else D(0), episode.open_quantity if episode else D(0)


def test_same_35_recipes():
    assert LIVE.keys() == rules.RECIPES.keys() and all(LIVE[k] is rules.RECIPES[k] for k in LIVE)


@pytest.mark.parametrize("key", sorted(rules.RECIPES))
@pytest.mark.parametrize("opts", [{}, dict(bid=".869", ask=".870"), dict(bid=".879", ask=".880")], ids=["usual", "lower", "low2"])
def test_every_recipe_buys_at_the_same_time_price_and_size(both, key, opts):
    pair = both((key, "100", 5))
    play(pair, stop=182, **opts)
    play(pair, start=182, stop=184, step=.5, **opts)
    play(pair, start=184, stop=490, step=4, **opts)
    play(pair, start=490, stop=496, step=.5, **opts)
    assert pair.live() == pair.paper() and len(pair.live()) <= 1
    assert held(pair)[0] == held(pair)[1]


def test_full_purchase(both):
    pair = both(("settle", "100", 5))
    play(pair, step=.5)
    assert pair.live() == pair.paper() == [("yes", D(".92"), D(5))]
    assert held(pair) == (5, 5) and money(pair)[0] == money(pair)[1] == 100 - net_buy_cost(D(".92"), D(5))


def test_partial_purchase(both):
    pair = both(("settle", "100", 50))
    play(pair, stop=180)
    # The first look sees plenty for sale. Only 20 are left when the order arrives.
    pair.exchange.checking = None
    submit = pair.exchange.submit

    def thin(payload):
        quote = json.loads(pair.feed.read_text())
        quote["bids"]["no"] = [[str(1 - D(".920")), "20"]]
        pair.feed.write_text(json.dumps(quote))
        return submit(payload)
    pair.exchange.submit = thin
    pair.frame(180)
    pair.frame(181.25)
    pair.frame(181.4, live=False, size="20")
    play(pair, start=182, stop=186, step=.5, size="20")
    assert pair.live() == pair.paper() == [("yes", D(".92"), D(50))]
    assert held(pair) == (20, 20) and money(pair)[0] == money(pair)[1]


# Five at 92 cents cost $4.6258 with the fee. The cushion adds $0.0105, which makes $4.6363.
@pytest.mark.parametrize("cash,cap,buys", [("4.64", None, 1), ("4.63", None, 0), ("100", "4.64", 1), ("100", "4.63", 0)])
def test_too_little_cash_and_the_game_limit_to_the_penny(both, cash, cap, buys):
    pair = both(("settle", cash, 5), cap=cap)
    play(pair, step=.5)
    assert pair.live() == pair.paper() and len(pair.paper()) == buys
    if not buys:
        assert pair.test.slots[0].event(MARKET["ticker"])["state"] == ("cap" if cap else "cash")
        assert pair.desk.statuses[1] == ("Combined round limit reached." if cap else "Not enough slot cash for this size.")


def test_two_slots_share_the_limit_and_one_direction(both):
    pair = both(("settle", "100", 5), ("goal_7", "100", 5), ("timer_5", "100", 5), cap="10")
    play(pair, step=.5)
    assert sorted(pair.live()) == sorted(pair.paper()) and len(pair.paper()) == 2


def test_an_unfilled_order_ends_the_game_for_both(both):
    pair = both(("settle", "100", 5))
    play(pair, stop=180)
    submit = pair.exchange.submit

    def gone(payload):
        quote = json.loads(pair.feed.read_text())
        quote["bids"]["no"] = [[".050", "500"]]
        pair.feed.write_text(json.dumps(quote))
        return submit(payload)
    pair.exchange.submit = gone
    pair.frame(180)
    pair.frame(181.25)
    pair.frame(181.4, live=False, bid=".949", ask=".950")
    play(pair, start=182, stop=240, step=.5)
    assert pair.live() == pair.paper() and len(pair.paper()) == 1 and held(pair) == (0, 0) and money(pair) == (100, 100)


@pytest.mark.parametrize("first,buys", [(1, 1), (4.9, 1), (5.1, 0), (90, 0)])
def test_late_opening(both, first, buys):
    pair = both(("settle", "100", 5))
    play(pair, start=first, step=.5)
    assert pair.live() == pair.paper() and len(pair.paper()) == buys


@pytest.mark.parametrize("delay,buys", [(1.4, 1), (1.6, 0)])
def test_old_price(both, delay, buys):
    pair = both(("settle", "100", 5))
    play(pair, stop=170)
    pair.frame(172)
    play(pair, start=172.5, stop=200, step=.5, delay=delay)
    assert pair.live() == pair.paper() and len(pair.paper()) == buys


def test_changed_fee(both):
    pair = both(("settle", "100", 5))
    play(pair, stop=170)
    play(pair, start=170, step=.5, multiplier="2")
    assert pair.live() == pair.paper() == []
    assert pair.test.slots[0].event(MARKET["ticker"])["state"] == "fee"
    play(pair, start=200, stop=204, step=.5)
    assert pair.live() == pair.paper() and len(pair.paper()) == 1


def test_price_recheck(both):
    pair = both(("settle", "100", 5))
    play(pair, stop=180)

    def moved():
        frame = snapshot(180.2, bid=".929", ask=".930")
        pair.now = OPEN + timedelta(seconds=180.2)
        pair.feed.write_text(json.dumps(pair.reader.consume(frame, pair.now), default=str))
    pair.exchange.checking = moved
    pair.desk.due = dict.fromkeys(pair.desk.due, 0)
    pair.frame(180)
    pair.exchange.checking = None
    pair.frame(181.3, live=False, bid=".929", ask=".930")
    assert pair.live() == pair.paper() == [] and pair.test.slots[0].missed_check
    assert pair.test.slots[0].event(MARKET["ticker"])["state"] == "recheck"


def test_live_code_is_the_code_under_test():
    assert live_desk.fresh.__module__ == "apex_live.desk" and utc_iso(OPEN)
