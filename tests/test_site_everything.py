"""One list with every practice account, sorted the way the owner asks."""
from datetime import timedelta
from decimal import Decimal as D
import json
import re

import pytest

from kalshi_btc_lab.favorites.recipes import RECIPES as FAVORITES
from kalshi_btc_lab.lab_plan import ALL, PERIOD, atomic, boundary
from kalshi_btc_lab.site import everything, words
from kalshi_btc_lab.site.data import FIRST, Files
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from kalshi_btc_lab.value.recipes import RECIPES as VALUE
import site_samples
from test_site import make, sign_in

HOME = "/compare/everything"


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    folder = tmp_path_factory.mktemp("everything") / "data"
    site_samples.legacy(folder, utc_now())
    app, store = make(folder)
    client = app.test_client()
    sign_in(client)
    yield client, folder
    store.close()


def account(key, net="0", trades=0, start="2000", **more):
    return dict(dict(key=key, name=key, start=start, since="2026-12-19T05:00:00Z", net=net, trades=trades, wins=trades, fees="0", drawdown="0"), **more)


def favorite(key="gap150_pct5", net="0", settled=0, **more):
    return dict(dict(key=key, start="100.0000", net=net, settled=settled, wins=settled, entered=settled, qualified=settled, fees="0", max_drawdown="0", status="active"), **more)


def detail(rows, key="gap150_pct5", total=None):
    return dict(mode="forward", key=key, total=len(rows) if total is None else total, rows=rows)


def publish(folder, first=(), rest=(), favorites=(), value=(), recent=None, at=None, boundary_at="2026-12-21T19:00:00Z"):
    at = at or utc_iso(utc_now())
    for path, data in ((FIRST, dict(as_of=at, accounts=list(first))), ("comparisons/results.json", dict(as_of=at, accounts=list(rest))),
                       ("favorites/forward.json", dict(at=at, boundary=boundary_at, recipes=list(favorites))),
                       ("value/results.json", dict(at=at, boundary=boundary_at, recipes=list(value))),
                       ("lab/recent.json", recent and dict(at=at, through=at, rows=recent))):
        if data:
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            atomic(folder / path, data)


def listed(folder, sort="return", back=False):
    return everything.listing(Files(folder), sort, back)


def keys(folder, sort, back=False):
    return [r["key"] for r in listed(folder, sort, back)["rows"]]


def shown(page):
    """The recipe names in the order the page lists them."""
    body = page.get_data(as_text=True).split("<tbody>")[1].split("</tbody>")[0]
    return re.findall(r'<th scope="row"><a href="([^"]+)">([^<]+)</a>', body)


def test_every_account_is_in_the_one_list(sample):
    client, folder = sample
    page = client.get(HOME)
    found = shown(page)
    assert page.status_code == 200 and len(found) == len(ALL) + len(FAVORITES) + len(VALUE) == 33
    links = {link for link, _ in found}
    assert links == {f"/compare/recipes/{k}" for k in ALL} | {f"/compare/favorites/forward/{r.key}" for r in FAVORITES} | {f"/compare/value/{r.key}" for r in VALUE}
    assert len({name for _, name in found}) == 33 and words.name("lower_settle") not in {name for _, name in found}
    for link in links:
        assert client.get(link).status_code == 200, link
    text = page.get_data(as_text=True)
    assert "33 recipes" in text and "could not be read" not in text and "stopped updating" not in text
    assert text.count("<small>Five-minute favorite, $100 since ") == 12 and text.count("<small>Cheap leader, $2,000 since ") == 17


def test_every_page_calls_a_five_minute_recipe_by_the_same_name(sample):
    client, _ = sample
    assert words.name("gap250_pct10") == "$250 gap, 10% of money"
    for address in (HOME, "/compare/favorites", "/compare/favorites/forward/gap250_pct10"):
        assert "$250 gap, 10% of money" in client.get(address).get_data(as_text=True), address
    for address in ("/compare/favorites", "/compare/favorites?games=old", "/compare/favorites/forward/gap250_pct10"):
        assert "available cash" not in client.get(address).get_data(as_text=True), address


def test_each_heading_sorts_best_first_and_then_the_other_way(tmp_path):
    publish(tmp_path, first=[account("hold", "100", 10, fees="1", drawdown="200"), account("later_hold", "-50", 4, wins=1, fees="4", drawdown="20")],
            rest=[account("settle", "300", 20, wins=15, fees="10", drawdown="900")],
            favorites=[favorite("gap150_pct5", "20", 5, wins=4, fees="1", max_drawdown="3")],
            recent={"hold": {"24": dict(count=1, net="5", known=True), "168": dict(count=9, net="-7", known=True)},
                    "later_hold": {"24": dict(count=1, net="9", known=True), "168": dict(count=4, net="-50", known=True)},
                    "settle": {"24": dict(count=0, net="0", known=False), "168": dict(count=20, net="300", known=True)}})
    best = dict(net=["settle", "hold", "gap150_pct5", "later_hold"], trades=["settle", "hold", "gap150_pct5", "later_hold"],
                won=["hold", "gap150_pct5", "settle", "later_hold"], drop=["later_hold", "gap150_pct5", "hold", "settle"],
                fee=["hold", "gap150_pct5", "settle", "later_hold"])
    best["return"] = ["gap150_pct5", "settle", "hold", "later_hold"]
    for sort, order in best.items():
        assert keys(tmp_path, sort) == order, sort
        assert keys(tmp_path, sort, True) == order[::-1], sort
    assert keys(tmp_path, "name") == ["gap150_pct5", "hold", "later_hold", "settle"]
    assert keys(tmp_path, "week") == ["settle", "hold", "later_hold", "gap150_pct5"]  # The favorite's own games were not published.


def test_what_nobody_knows_is_a_dash_and_stays_last_both_ways(tmp_path):
    publish(tmp_path, first=[account("hold"), account("later_hold", "3", 2)], recent={"later_hold": {"24": dict(count=2, net="3", known=True)}, "hold": {"24": dict(count=0, net="0", known=False)}})
    for sort in ("day", "won", "fee", "drop"):
        assert keys(tmp_path, sort)[-1] == keys(tmp_path, sort, True)[-1] == "hold", sort
    row = next(r for r in listed(tmp_path)["rows"] if r["key"] == "hold")
    assert row["day"] is row["won"] is row["fee"] is row["drop"] is None and row["net"] == 0


def test_returns_compare_accounts_that_started_with_different_money(tmp_path):
    publish(tmp_path, first=[account("hold", "50", 5, drawdown="100"), account("later_hold", "50", 5, start="100", drawdown="10")])
    rows = {r["key"]: r for r in listed(tmp_path)["rows"]}
    assert (rows["hold"]["return"], rows["later_hold"]["return"]) == (D("2.5"), D("50"))
    assert (rows["hold"]["drop"], rows["later_hold"]["drop"]) == (D("5"), D("10"))


def test_recent_favorites_come_from_their_own_finished_games(tmp_path):
    end = boundary(utc_now())
    game = lambda back, net, state="settled": dict(ticker=str(back), closed=utc_iso(end - back * PERIOD), state=state, net=net)
    publish(tmp_path, favorites=[favorite("gap150_pct5", "6", 3, qualified=5, entered=4), favorite("gap150_pct10", "6", 3, qualified=900)], boundary_at=utc_iso(end - timedelta(days=30)))
    (tmp_path / "favorites/forward").mkdir()
    # The first of 96 games in a day closed 95 games ago. One that closed exactly a day ago belongs to the day before.
    atomic(tmp_path / "favorites/forward/gap150_pct5.json", detail([game(0, "1"), game(3, None, "missed"), game(4, None, "open"), game(95, "2"), game(96, "3")]))
    # The file keeps only the newest games. When they don't reach back a week, the week is unknown.
    atomic(tmp_path / "favorites/forward/gap150_pct10.json", detail([game(n, "1") for n in range(200)], "gap150_pct10", 900))
    rows = {r["key"]: r for r in listed(tmp_path)["rows"]}
    assert (rows["gap150_pct5"]["day"], rows["gap150_pct5"]["week"]) == (D(3), D(6))
    assert (rows["gap150_pct10"]["day"], rows["gap150_pct10"]["week"]) == (D(96), None)
    # A games file that does not belong to these totals, or that is damaged, says nothing. The account stays.
    games = [game(n, "1") for n in range(5)]
    good = detail(games)
    for wrong in (dict(good, key="gap150_pct10"), dict(good, total=6), dict(good, rows=[]), dict(good, rows=[*games[:4], game(9, "NaN")]), dict(good, rows=7), 5,
                  dict(good, rows=[*games, game(9, "1")]), dict(good, rows=[games[0], game(700, "1")]), dict(good, rows=[*games[:4], games[0]]), dict(good, rows=[*games[:4], game(9, "1", "odd")])):
        atomic(tmp_path / "favorites/forward/gap150_pct5.json", wrong)
        row = next(r for r in listed(tmp_path)["rows"] if r["key"] == "gap150_pct5")
        assert (row["day"], row["week"], row["net"]) == (None, None, D(6)), wrong


def test_a_favorite_without_a_finished_trade_has_no_recent_result(tmp_path):
    publish(tmp_path, favorites=[favorite()])
    (tmp_path / "favorites/forward").mkdir()
    atomic(tmp_path / "favorites/forward/gap150_pct5.json", detail([]))
    row, = listed(tmp_path)["rows"]
    assert row["day"] is row["week"] is row["won"] is row["fee"] is None and row["net"] == 0


def test_fees_per_trade_count_every_trade_that_paid_one(tmp_path):
    # A favorite's fees include the trade it still holds. An always-on account's fees cover finished trades only.
    publish(tmp_path, first=[account("hold", "5", 2, fees="1", open=1)], favorites=[favorite(net="1", settled=1, entered=2, qualified=2, fees="2")])
    rows = {r["key"]: r for r in listed(tmp_path)["rows"]}
    assert (rows["hold"]["fee"], rows["gap150_pct5"]["fee"]) == (D("0.5"), D(1))


@pytest.mark.parametrize("damage", [dict(net="NaN"), dict(net="Infinity"), dict(start="0"), dict(start="-5"), dict(trades=-1), dict(wins=9), dict(fees=None), dict(drawdown="x"),
                                    dict(net="1e30"), dict(trades=2.5), dict(trades="2"), dict(wins=True)])
def test_one_damaged_account_never_takes_the_others_with_it(tmp_path, damage):
    publish(tmp_path, first=[dict(account("hold", "5", 2), **damage), account("later_hold", "5", 2)], rest=[account("settle", "5", 2), account("settle", "99", 2), account("no_stop")],
            favorites=[*(favorite(r.key) for r in FAVORITES[2:]), favorite("gap150_pct10", settled=2, entered=10, qualified=3)],
            value=[*(favorite(r.key, start="2000") for r in VALUE[1:]), favorite("second_opinion", start="2000", settled=1, wins=2)],
            recent={"later_hold": {"24": dict(count=1, net="NaN", known=True), "168": dict(count=1, net="4", known=True)}})
    for sort in everything.SORTS:
        found = listed(tmp_path, sort)
        assert len(found["rows"]) == 1 + 1 + 10 + 16
    assert {words.name(k) for k in ("hold", "settle", "gap150_pct5", "gap150_pct10", "second_opinion")} == set(found["missing"]) and words.name("later_hold") not in found["missing"]
    later = next(r for r in found["rows"] if r["key"] == "later_hold")
    assert (later["net"], later["day"], later["week"]) == (D(5), None, D(4))


def test_a_missing_account_is_named_on_the_page(sample):
    client, folder = sample
    path = folder / "favorites/forward.json"
    whole = path.read_text()
    try:
        data = json.loads(whole)
        atomic(path, dict(data, recipes=data["recipes"][1:]))
        text = client.get(HOME).get_data(as_text=True)
        assert "32 recipes. " in text and "1 recipe could not be read and is not in the list: $150 gap, 5% of money." in text
        atomic(path, dict(data, recipes=data["recipes"][7:]))
        text = client.get(HOME).get_data(as_text=True)
        assert "7 recipes could not be read and are not in the list." in text and f"{words.name(data['recipes'][6]['key'])}.</p></details>" in text
    finally:
        path.write_text(whole)


def test_a_group_that_stopped_or_never_reported_is_named(tmp_path):
    app, store = make(tmp_path)
    client = app.test_client()
    sign_in(client)
    try:
        assert "No accounts have reported yet" in client.get(HOME).get_data(as_text=True)
        publish(tmp_path, first=[account("hold", "5", 1)])
        (tmp_path / "favorites/forward.json").unlink()
        text = client.get(HOME).get_data(as_text=True)
        assert "Five-minute favorites have not reported yet" in text and len(shown(client.get(HOME))) == 1
        publish(tmp_path, first=[account("hold", "5", 1)], favorites=[favorite()], at=utc_iso(utc_now() - timedelta(hours=2)))
        text = client.get(HOME).get_data(as_text=True)
        assert "The first practice accounts stopped updating" in text and "Five-minute favorites stopped updating" in text and "–" in text
        for broken in ("{", "[]", "{}", '{"as_of": 5, "accounts": [{"key": "hold"}, 7, {"key": "nope"}]}', '{"accounts": 3}'):
            (tmp_path / FIRST).write_text(broken)
            assert client.get(HOME).status_code == 200, broken
    finally:
        store.close()


def test_headings_say_how_the_list_is_sorted(sample):
    client, _ = sample
    text = client.get(HOME).get_data(as_text=True)
    assert text.count("aria-sort=") == 1 and re.search(r'<th[^>]*aria-sort="descending"[^>]*><a href="/compare/everything\?sort=return&amp;back=1"', text)
    text = client.get(HOME + "?sort=drop").get_data(as_text=True)
    assert re.search(r'<th[^>]*aria-sort="ascending"[^>]*><a href="/compare/everything\?sort=drop&amp;back=1"', text)
    text = client.get(HOME + "?sort=drop&back=1").get_data(as_text=True)
    assert re.search(r'<th[^>]*aria-sort="descending"[^>]*><a href="/compare/everything\?sort=drop"', text)
    # An address someone typed by hand shows the normal list.
    assert shown(client.get(HOME + "?sort=nonsense&back=7")) == shown(client.get(HOME))
    # A phone hides the headings, so the same choices are in a list there.
    assert text.count('<span class="plain">') == 9
    assert re.search(r'<select id="sort"[^>]*data-go', text)
