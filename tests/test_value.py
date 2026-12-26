"""What the value recipes know and decide, on invented prices only."""
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
import json
import math
from pathlib import Path
import re

from flask import Flask
import pytest

from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.practice_api import register
from kalshi_btc_lab.value import facts as facts_module, model, words
from kalshi_btc_lab.value.facts import CHECKS, REASONS, Earlier, Facts, blend, judge, overpriced, upset
from kalshi_btc_lab.value.model import Index
from kalshi_btc_lab.value.recipes import KEYS, RECIPES, ZERO, Bought, ceiling, to_buy


def when(*args):
    return int(datetime(*args, tzinfo=UTC).timestamp())


# Ten in the morning on a Wednesday in New York, the busiest time of the week, and two at night.
BUSY, NIGHT, SATURDAY = when(2026, 12, 16, 15), when(2026, 12, 16, 7), when(2026, 12, 19, 7)


def series(price, first, last):
    index = Index()
    for second in range(first, last):
        index.add(second, price(second))
    return index


def waves(second):
    t = second - BUSY
    return 100000 + 60 * math.sin(t / 700) + 12 * math.sin(t / 11) + 5 * math.sin(t / 3)


# Worked out separately from the app: the variances, the forecast, both chances, the largest moves of the last hour.
@pytest.mark.parametrize("minute,strike,windows,ahead,lead,chance,second,five,same", [
    (3, 99990, (8.23206, 8.33824, 8.42328, 8.41792), 9.99452, 18.8716, .582866, .599257, 44.7998, 82.7332),
    (8, 99985, (8.5912, 8.49569, 8.42897, 8.42588), 9.06131, 50.4831, .768599, .812195, 44.7998, 47.3367),
    (12, 100060, (8.15874, 8.44135, 8.42424, 8.41736), 7.7067, 2.1561, .520741, .525218, 44.7998, 42.4143),
])
def test_the_forecast_and_both_chances(minute, strike, windows, ahead, lead, chance, second, five, same):
    moment = BUSY + 60 * minute
    index = series(waves, BUSY - 5 * 3600, moment)
    found = index.variances(moment - 1)
    assert [found[m] for m in (5, 15, 60, 240)] == pytest.approx(windows, abs=1e-5)
    variance = model.forecast(found, moment, minute)
    assert variance == pytest.approx(ahead, rel=2e-5)
    now = index.at(moment - 1) - strike
    assert now == pytest.approx(lead, abs=1e-4)
    assert model.chance(now, variance, minute) == pytest.approx(chance, abs=1e-5)
    assert model.normal_chance(now, found, minute) == pytest.approx(second, abs=1e-6)
    assert index.moves(moment, 5) == pytest.approx(five, abs=1e-4)
    assert index.moves(moment, 15 - minute) == pytest.approx(same, abs=1e-4)


def test_fat_tails_match_the_printed_tables():
    for x, degrees, area in ((2.132, 4, .95), (4.604, 4, .995), (2.015, 5, .95), (4.032, 5, .995), (0, 4, .5), (0, 5, .5)):
        assert model.student(x, degrees) == pytest.approx(area, abs=1e-4)
        assert model.student(-x, degrees) == pytest.approx(1 - area, abs=1e-4)


def test_a_missing_second_repeats_the_last_price_for_five_seconds():
    index = Index()
    index.add(100, 5.0)
    index.add(100, 9.0)
    assert [index.at(s) for s in (99, 100, 105, 106)] == [None, 5.0, 5.0, None]
    # Four of five steps are enough, and one fewer is not.
    whole = series(lambda t: 2 * (t % 2), 0, 700)
    assert whole.variances(699, (5,)) == {5: .8}
    for start, known in ((394, True), (520, False)):
        holed = series(lambda t: 2 * (t % 2), start, 700)
        assert (holed.variances(699, (5,))[5] is not None) is known
    index = series(float, 0, 700)
    index.forget(650)
    assert index.at(649) is None and index.at(650) == 650


def test_the_week_follows_new_york():
    # Monday at midnight, Saturday at noon, Sunday at half past seven in the evening. New York is five hours behind.
    for moment, usual in ((when(2026, 12, 14, 5), .6001), (when(2026, 12, 19, 17), .4963), (when(2026, 12, 21, 0, 30), 1.6827)):
        assert model.clock(moment) == usual
    # Four hours behind in summer.
    assert model.clock(when(2026, 7, 13, 4)) == .6001
    assert model.clock(BUSY + 1740, 2) == pytest.approx((3.6101 + 3.0268) / 2)
    assert [model.weekend(when(2026, 12, *at)) for at in ((19, 4, 59), (19, 5), (21, 4, 59), (21, 5))] == [False, True, True, False]


def test_two_opinions_are_mixed_by_their_odds():
    assert blend(.8, .8, .7) == pytest.approx(.8)
    assert blend(.8, .9, .7) == pytest.approx(1 / (1 + math.exp(-(.7 * math.log(4) + .3 * math.log(9)))))
    # Nobody is ever completely sure.
    assert blend(1, 1, .7) == pytest.approx(.998) and blend(0, 0, .7) == pytest.approx(.002)


# One game, looked at after a few minutes. Bitcoin rose by $30 in the first four minutes and then stood almost still.

def rising(opened, up=30.0):
    def price(second):
        return 100000 + 2 * (second % 2) + up * min(max((second - opened) / 240, 0), 1)
    return price


def look(minute=6, *, opened=NIGHT, strike=100000.0, up=30.0, bid=".79", spread=".01", past=None, shaken=False, costly=None,
         low=".78", index=None, down=False):
    """Judge the game as it stands. `down` plays the mirror image, in which Down leads."""
    moment = opened + 60 * minute
    plain = rising(opened, up)
    index = index or series((lambda t: 200000 - plain(t)) if down else plain, opened - 5 * 3600, moment)
    bids = (D(bid), 1 - D(bid) - D(spread))
    return judge(minute, opened, moment - 1, bids[::-1] if down else bids, index, 200000 - strike if down else strike,
                 lambda side, seconds: D(low) if low else None, past or {}, shaken, costly)


def test_the_two_sides_are_treated_alike():
    up, down = look(), look(down=True)
    assert (up.side, down.side) == ("yes", "no")
    assert replace(down, side="yes", index=up.index, strike=up.strike) == replace(up)
    assert (up.bid, up.ask, up.mid, up.lead) == (D(".79"), D(".80"), D(".795"), 32.0)
    # The app keeps the facts as text and must read back exactly the same ones.
    assert Facts.load(json.loads(up.text())) == up


def test_worth_is_measured_against_the_price_with_its_fee():
    f = look()
    paid = .8 + .07 * .8 * .2
    assert f.edge == pytest.approx(blend(.795, f.chance, .7) - paid)
    assert f.cautious == pytest.approx(blend(.795, f.chance, .85) - paid)
    assert f.discount == pytest.approx(min(f.chance, f.second) - .8)
    assert f.value and f.tight and not look(spread=".03").tight and not look(spread=".03").value
    assert not look(bid=".78").value and not look(minute=10).value and not look(up=5.0).value


@pytest.mark.parametrize("changes,reason", [
    (dict(bids=(None, D(".20"))), "no_prices"), (dict(bids=(D(".79"), None)), "no_prices"),
    (dict(index=series(rising(NIGHT), NIGHT - 3 * 3600, NIGHT + 360)), "index_history"),
    (dict(index=series(lambda t: 100030.0, NIGHT - 5 * 3600, NIGHT + 360)), "index_history"),
    (dict(index=Index()), "index_history"),
])
def test_without_a_core_number_the_minute_is_skipped(changes, reason):
    given = dict(bids=(D(".79"), D(".20")), index=series(rising(NIGHT), NIGHT - 5 * 3600, NIGHT + 360)) | changes
    assert judge(6, NIGHT, NIGHT + 359, given["bids"], given["index"], 100000.0, lambda *_: None, {}, False, None) == reason


def test_a_level_market_counts_as_up_and_can_have_a_lead_below_zero():
    f = look(bid=".495", up=-30.0)
    assert (f.side, f.lead < 0, f.chance < .5) == ("yes", True, True)


def test_each_reason_on_its_own():
    f = look()
    # Nothing is known about the minutes before, so only what is known counts. The game opened level with the price to beat.
    assert set(f.reasons) == {"own_lead", "calm", "big_discount"}
    assert "own_lead" not in look(strike=99980.0).reasons
    past = {4: replace(f, minute=4, edge=0.0), 5: replace(f, minute=5)}
    assert set(look(past=past).reasons) == {"held", "paused", "own_lead", "big_discount", "calm"}
    # Held needs the same side and no loss two minutes ago, paused a price that did not rise in the last minute.
    assert "held" not in look(past={4: replace(f, side="no")}).reasons
    assert "held" not in look(past={4: replace(f, edge=-.001)}).reasons
    assert "held" not in look(past={5: f}).reasons
    assert "paused" not in look(past={5: replace(f, mid=D(".794"))}).reasons
    assert "paused" in look(past={5: replace(f, side="no", mid=D(".20"))}).reasons
    assert "paused" not in look(past={5: replace(f, side="no", mid=D(".21"))}).reasons
    # A discount needs both opinions, and a worth above the price.
    assert "big_discount" not in look(bid=".86").reasons


def test_calm_looks_at_the_lowest_bid_of_two_and_of_four_minutes():
    def lowest(two, four):
        index = series(rising(NIGHT), NIGHT - 5 * 3600, NIGHT + 360)
        return judge(6, NIGHT, NIGHT + 359, (D(".79"), D(".20")), index, 100000.0,
                     lambda side, seconds: {120: two, 240: four}.get(seconds), {}, False, None)

    for two, four, reason, check in ((".7451", None, True, True), (".745", ".72", True, False), (".745", ".715", False, False),
                                     (None, ".72", True, False), (None, None, False, False)):
        f = lowest(two and D(two), four and D(four))
        assert ("calm" in f.reasons, "calm" in f.checks) == (reason, check)


def test_four_ways_to_be_off_guard():
    assert "off_guard" not in look().reasons
    assert "off_guard" in look(opened=SATURDAY).reasons and look(opened=SATURDAY).weekend
    assert "off_guard" in look(opened=BUSY).reasons and look(opened=BUSY).clock == 3.6101
    assert "off_guard" in look(shaken=True).reasons

    # Quiet again after the largest move of the hour.
    def settled(size):
        return series(lambda t: rising(NIGHT)(t) + size * min(max((t - NIGHT + 1500) / 60, 0), 1) - size, NIGHT - 5 * 3600, NIGHT + 360)
    assert "off_guard" in look(index=settled(500)).reasons
    assert "off_guard" not in look(index=settled(20)).reasons
    # An hour of trembling without one large move does not count.
    trembling = series(lambda t: rising(NIGHT)(t) + 20 * (t % 2) * (t < NIGHT), NIGHT - 5 * 3600, NIGHT + 360)
    assert "off_guard" not in look(index=trembling).reasons


def test_each_check_on_its_own():
    # Ahead by $32. The largest move of the last hour was $30, and far enough would be $34.
    f = look()
    assert set(f.checks) == {"calm", "chance", "quiet_time", "beats_last_hour", "never_weak", "picking_up"}
    assert "quiet_time" not in look(opened=BUSY).checks
    assert "chance" not in look(bid=".95").checks
    assert "never_weak" not in look(low=".59").checks and "never_weak" in look(low=".60").checks
    assert "never_weak" not in look(low=None).checks
    assert "beats_last_hour" not in look(strike=100003.0).checks and "far_enough" in look(strike=99997.0).checks
    assert "overpriced" in look(costly=True).checks and "overpriced" not in look(costly=False).checks
    # Six minutes after the climb, the last five minutes are quieter than the hour.
    assert "picking_up" not in look(minute=10).checks


def test_the_first_minutes_know_less_and_never_guess():
    f = look(minute=1)
    assert not {"held", "paused"} & set(f.reasons) and "never_weak" not in f.checks and not f.again


def test_again_needs_two_minutes_and_the_same_side():
    f = look()
    assert f.value and not f.again
    for past, again in (({4: f}, True), ({5: f}, False), ({3: f, 5: replace(f, value=False)}, True), ({4: replace(f, side="no")}, False),
                        ({3: replace(f, side="no"), 4: f}, False), ({4: replace(f, value=False)}, False)):
        assert look(past={m: replace(p, minute=m) for m, p in past.items()}).again is again


def fact(**changes):
    """A leader at 90 cents at minute 6 that no recipe wants."""
    plain = dict(minute=6, side="yes", bid=D(".89"), ask=D(".90"), mid=D(".895"), index=100030.0, strike=100000.0, lead=30.0,
                 chance=.9, second=.9, edge=-.01, cautious=-.01, discount=0.0, clock=1.0, weekend=False, tight=True,
                 value=False, again=False, reasons=(), checks=())
    return Facts(**plain | changes)


def test_a_beaten_favorite_leaves_the_market_unsure():
    sure, unsure = fact(minute=8, ask=D(".80")), fact(minute=8, ask=D(".79"))
    # Each game starts where the one before it ended.
    lost, won = Earlier(100.0, eight=sure), Earlier(99.0, eight=sure)
    start = NIGHT
    assert upset(start, 99.99, {start - 900: lost}) and not upset(start, 100.0, {start - 900: lost})
    assert not upset(start, 99.99, {start - 900: Earlier(100.0, eight=unsure)})
    assert not upset(start, 99.99, {start - 900: Earlier(100.0)}) and not upset(start, 99.99, {})
    assert upset(start, 100.0, {start - 900: won, start - 1800: lost})
    # The game before last cannot be judged without the one after it, and older games no longer count.
    assert not upset(start, 100.0, {start - 1800: lost})
    assert not upset(start, 100.0, {start - 900: Earlier(100.0), start - 1800: Earlier(100.0), start - 2700: lost})
    assert not upset(start, 101.0, {start - 900: Earlier(100.0, eight=replace(sure, side="no"))}) is False


def test_expected_moves_are_compared_with_what_came():
    # The index climbs a dollar a second, so five seconds bring $5 and the variance is 5 per second.
    index = series(float, NIGHT - 5 * 3600, NIGHT)
    mid = D(str(round(model.NORMAL.cdf(1), 6)))
    level = math.sqrt(5 * model.room(5))

    def games(*leads, **changes):
        return {NIGHT - 900 * back: Earlier(1.0, five=lead and fact(minute=5, mid=mid, lead=lead * level, **changes))
                for back, lead in enumerate(leads, 1)}
    assert overpriced(NIGHT, games(1.1, 1.1, .9, 1.1), index) is True
    assert overpriced(NIGHT, games(1.1, .8, .8, 1.1), index) is False
    assert overpriced(NIGHT, games(1.1, 1.1, 1.1), index) is None
    assert overpriced(NIGHT, games(1.1, None, 1.1, 1.1, None, 1.1), index) is True
    # Only the newest eight count, and only clear favorites that really led.
    assert overpriced(NIGHT, games(*[1.1] * 8, *[.1] * 8), index) is True
    assert overpriced(NIGHT, games(*[1.1] * 3, *[-1.1] * 5), index) is None
    assert overpriced(NIGHT, {k: replace(g, five=replace(g.five, mid=D(".69"))) for k, g in games(*[1.1] * 6).items()}, index) is None


def test_seventeen_different_recipes():
    assert len(RECIPES) == len(KEYS) == len({r.name for r in RECIPES}) == 17
    assert not any(r.wants(fact()) for r in RECIPES)
    assert all(r.steps[-1] == r.share for r in RECIPES if r.steps)
    assert set(REASONS) & set(CHECKS) == {"calm"} and (len(REASONS), len(CHECKS)) == (6, 8)


GOOD = dict(edge=.01, value=True)
ALL6 = REASONS


@pytest.mark.parametrize("key,yes,no", [
    ("second_opinion", dict(edge=.01), (dict(edge=.0099), dict(minute=10), dict(ask=D(".799")), dict(ask=D(".986")), dict(tight=False))),
    ("big_discount", dict(discount=.07), (dict(discount=.069), dict(minute=9), dict(ask=D(".79")), dict(tight=False))),
    ("paused_price", dict(value=True, reasons=("paused", "own_lead")), (dict(value=False), dict(reasons=("paused",)), dict(reasons=("own_lead",)))),
    ("cheap_and_paused", dict(again=True, reasons=("paused",)), (dict(again=False), dict(reasons=()))),
    ("still_cheap", dict(again=True, reasons=("own_lead",)), (dict(again=False), dict(reasons=("held",)))),
    ("cautious_opinion", dict(cautious=.003), (dict(cautious=.0029), dict(minute=10), dict(ask=D(".79")), dict(tight=False))),
    ("four_reasons", dict(value=True, reasons=ALL6[:4]), (dict(value=False), dict(reasons=ALL6[:3]))),
    ("five_reasons", dict(value=True, reasons=ALL6[1:]), (dict(value=False), dict(reasons=ALL6[:4]))),
    ("build_up", dict(value=True, reasons=ALL6[:2]), (dict(value=False), dict(reasons=ALL6[:1]))),
    ("in_thirds", dict(value=True, reasons=("own_lead",)), (dict(value=False), dict(reasons=("held",)))),
    ("near_sure", dict(ask=D(".901"), edge=0.0, reasons=("held", "own_lead")),
     (dict(ask=D(".90")), dict(edge=-.0001), dict(minute=2), dict(minute=10), dict(reasons=("held",)), dict(tight=False))),
    ("calm_leader", dict(ask=D(".985"), edge=0.0, checks=("calm",)),
     (dict(ask=D(".986")), dict(edge=-.0001), dict(minute=2), dict(minute=10), dict(checks=(), reasons=("calm",)))),
    ("yardstick", dict(value=True), (dict(value=False),)),
    ("eight_checks", dict(minute=13, checks=CHECKS[:6]), (dict(checks=CHECKS[:5]), dict(minute=2), dict(ask=D(".79")), dict(tight=False))),
    ("weekend_shift", dict(value=True, weekend=True, reasons=("held",)), (dict(value=False), dict(weekend=False), dict(reasons=("own_lead",)))),
    ("off_guard", dict(value=True, reasons=("off_guard", "own_lead", "paused")),
     (dict(value=False), dict(reasons=("off_guard", "own_lead")), dict(reasons=("own_lead", "paused", "held")), dict(reasons=("off_guard", "paused")))),
    ("seventies", dict(ask=D(".70"), discount=.06, reasons=ALL6[:3]),
     (dict(ask=D(".80")), dict(ask=D(".6999")), dict(discount=.059), dict(minute=10), dict(reasons=ALL6[:2]), dict(tight=False))),
])
def test_what_each_recipe_wants(key, yes, no):
    recipe = KEYS[key]
    assert recipe.wants(fact(**yes)) == (recipe.steps[2] if recipe.steps else recipe.share) > 0
    for change in no:
        assert recipe.wants(fact(**yes | change)) == 0


def test_the_stakes_are_the_agreed_ones():
    assert {r.key: str(r.share) for r in RECIPES} == dict(
        second_opinion="0.02", big_discount="0.025", paused_price="0.025", cheap_and_paused="0.025", still_cheap="0.025",
        cautious_opinion="0.025", four_reasons="0.03", five_reasons="0.03", build_up="0.035", in_thirds="0.01", near_sure="0.03",
        calm_leader="0.04", yardstick="0.015", eight_checks="0.04", weekend_shift="0.025", off_guard="0.025", seventies="0.01")
    assert {r.key: (r.buys, r.apart) for r in RECIPES if r.buys > 1} == dict(build_up=(4, 1), in_thirds=(3, 2))


def walk(key, *minutes):
    """Go through a game and return what the recipe spends at each minute, in thousandths of the account."""
    recipe, bought, spent = KEYS[key], [], []
    for minute, side, wanted in minutes:
        share = to_buy(recipe, D(wanted) / 1000, minute, side, bought)
        spent.append(float(1000 * share))
        if share:
            bought.append(Bought(minute, side, share))
    return spent


def test_most_recipes_buy_once_and_two_buy_in_steps():
    assert walk("yardstick", (2, "yes", 0), (3, "yes", 15), (4, "yes", 15), (5, "no", 15)) == [0, 15, 0, 0]
    # Up to its target, never down, never on the other side, and at most four times.
    assert walk("build_up", (1, "yes", "7.5"), (2, "yes", "7.5"), (3, "yes", "22.5"), (4, "yes", 15), (5, "yes", 0),
                (6, "yes", 35), (7, "no", 35)) == [7.5, 0, 15, 0, 0, 12.5, 0]
    assert walk("build_up", *((m, "yes", w) for m, w in enumerate(("7.5", 15, "22.5", 30, 35), 1))) == [7.5, 7.5, 7.5, 7.5, 0]
    assert walk("build_up", (1, "yes", 30), (2, "yes", 33), (3, "yes", 35)) == [30, 0, 5]
    # Three purchases, two minutes apart.
    assert walk("in_thirds", *((m, "yes", 10) for m in range(1, 9))) == [10, 0, 10, 0, 10, 0, 0, 0]
    assert walk("in_thirds", (1, "yes", 10), (3, "no", 10), (4, "yes", 10)) == [10, 0, 10]
    assert to_buy(KEYS["yardstick"], ZERO, 3, "yes", []) == 0


def test_an_order_may_pay_a_cent_more_but_never_a_dollar():
    assert [str(ceiling(D(p))) for p in (".80", ".979", ".985")] == ["0.81", "0.989", "0.99"]


def test_names_in_the_facts_are_the_ones_the_recipes_ask_for():
    asked = {"paused", "own_lead", "held", "off_guard"}
    assert asked <= set(facts_module.REASONS) and "calm" in facts_module.CHECKS


def test_everything_that_a_page_can_show_has_words():
    assert set(words.DOES) == set(KEYS)
    assert set(words.REASONS) == set(REASONS) and set(words.CHECKS) == set(CHECKS)
    package = Path(facts_module.__file__).parent
    rules = (package / "recipes.py").read_text(encoding="utf-8").split("RECIPES = ", 1)[1].split("Recipe(")[1:]
    assert set(words.CHECKED) == {text.split('"')[1] for text in rules if "f.checks" in text}
    # Every reason for a skipped minute or a missed purchase, as written in the code that gives it.
    code = "".join((package / f"{name}.py").read_text(encoding="utf-8") for name in ("facts", "watch", "execution", "forward"))
    shared = (package.parent / "favorites" / "execution.py").read_text(encoding="utf-8")
    found = set(re.findall(r'"((?:book|fee|index|budget|no|strike)_[a-z_]+|brti|strike|late)"', code + shared))
    assert found - set(words.SKIPS) <= {"no_offers", "strike_value"}, "a reason without words"
    assert set(words.SKIPS) <= found, "words for a reason that nothing gives"
    for text in (*(words.rule(key) for key in KEYS), *words.SKIPS.values(), *(w for pair in (*words.REASONS.values(), *words.CHECKS.values()) for w in pair)):
        assert text[0].isupper() and "_" not in text and "  " not in text
    assert words.spends("in_thirds") == "It spends 1% of its money each time, up to 3 times per game and at least 2 minutes apart."
    assert words.spends("build_up") == "It holds 0.75% to 3.5% of its money per game, in up to 4 buys."
    assert words.spends("yardstick") == "It spends 1.5% of its money per game."


def test_scripts_read_the_published_reports_and_nothing_else(tmp_path):
    app = Flask(__name__)
    register(app, LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=False))
    client, base = app.test_client(), "/api/practice/value"
    folder = tmp_path / "value" / "recipes"
    for address in (base, base + "/now", base + "/yardstick"):
        assert client.get(address).status_code == 503
    folder.mkdir(parents=True)
    for name in ("results.json", "now.json", "recipes/yardstick.json"):
        (tmp_path / "value" / name).write_text(f'{{"file": "{name}"}}', encoding="utf-8")
    (tmp_path / "value" / "wallets.json").write_text("{}", encoding="utf-8")
    for address, name in ((base, "results.json"), (base + "/now", "now.json"), (base + "/yardstick", "recipes/yardstick.json")):
        answer = client.get(address)
        assert answer.status_code == 200 and answer.get_json() == {"file": name}
    for key in ("wallets", "results", "hold", "..%2Fresults", "%2e%2e/results.json"):
        assert client.get(f"{base}/{key}").status_code == 404
    assert client.post(base).status_code == 405
