"""The website: who gets in, what each page says when things are missing, and the words it builds from numbers."""
from datetime import timedelta
from decimal import Decimal as D
import html
import json
import re
import shutil

import pytest

from kalshi_btc_lab.analysts import catalog as said
from kalshi_btc_lab.auth import hash_password
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab import lab_plan
from kalshi_btc_lab.lab_plan import PERIOD, atomic, boundary
from kalshi_btc_lab.recipe_tests import engine, plan as rules
from kalshi_btc_lab.site import data as files, words
from kalshi_btc_lab.site.app import safe_next
from kalshi_btc_lab.site.data import ticker_for
from kalshi_btc_lab.site.plain import plain
from kalshi_btc_lab.site.serve import build
from kalshi_btc_lab.site.views import Views
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from kalshi_btc_lab.value import words as value_words
from kalshi_btc_lab.value.recipes import KEYS as VALUE
import site_demo
import site_samples

PASSWORD = "only-for-this-test"
HASH = hash_password(PASSWORD)
TEST = "2a" * 12
SETUPS = {TEST: (3, dict(slots=[dict(key="no_stop", cash="60", size=5), dict(key="hold", cash="40", size=4)], cap="9", days=7))}
PAGES = ["/", "/tests/new", "/compare", "/compare?period=week", "/compare?period=all", "/compare/recipes/settle", "/compare/fair", "/compare/fair?period=all&detail=settle",
         "/compare/everything", "/compare/favorites", "/compare/favorites?games=old", "/compare/favorites/forward/", "/compare/value", "/compare/value/build_up", "/compare/wait", "/games", "/research", "/settings", "/round"]


def make(folder, **changes):
    options = dict(data_dir=folder, research_dir=None, cookie_secure=False, dashboard_username="owner", dashboard_password_hash=HASH, dashboard_session_secret="s" * 40)
    return build(LabConfig(**dict(options, **changes)))


def token(page):
    return re.search(rb'name="csrf_token"\s+value="([a-f0-9]+)"', page.data).group(1).decode()


def sign_in(client, password=PASSWORD, **options):
    page = client.get("/login", **options)
    return client.post("/login", data=dict(username="owner", password=password, csrf_token=token(page)), **options)


@pytest.fixture(scope="module")
def full(tmp_path_factory):
    folder = tmp_path_factory.mktemp("site") / "data"
    now = utc_now()
    site_samples.legacy(folder, now)
    site_demo.past(folder, now, SETUPS)
    atomic(folder / "recipe-tests/report/compare.json", site_demo.totals(now))
    atomic(folder / "discovery/brief.json", site_demo.briefing(now))
    app, store = make(folder)
    yield app, folder
    store.close()


@pytest.fixture
def client(full):
    client = full[0].test_client()
    assert sign_in(client).status_code == 302
    return client


@pytest.fixture
def empty(tmp_path):
    app, store = make(tmp_path)
    client = app.test_client()
    sign_in(client)
    yield client, tmp_path
    store.close()


def pages():
    key = sorted(site_samples.FAVORITES, key=lambda r: r.key)[0].key
    return [p + key if p.endswith("forward/") else p for p in PAGES] + [f"/tests/{TEST}", f"/tests/new?from={TEST}"]


def test_every_page_works_with_everything_running(client):
    for address in pages():
        page = client.get(address)
        text = page.get_data(as_text=True)
        assert page.status_code == 200, address
        assert "<h1" in text or address == "/round", address
        assert not re.search(r"<script(?![^>]*\ssrc=)|\sstyle=|\son\w+=|https?://(?!www\.w3\.org)", text), address
        assert not re.search(r"\bNone\b(?! yet)", re.sub(r"<[^>]+>", " ", text)) and "Undefined" not in text, address


def test_every_page_works_with_nothing_at_all_and_says_so(empty):
    client, _ = empty
    for address in PAGES:
        if address.endswith("/"):
            continue
        if address == "/":
            assert client.get("/").status_code == 200
        page = client.get(address)
        assert page.status_code == 200, address
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page.get_data(as_text=True)))
        assert re.search(r"not |n't |no |No |yet|Nothing|stopped|missing", text), (address, text)


def test_an_unreadable_file_is_missing_not_a_crash(empty):
    client, folder = empty
    for name in ("recipe-tests/report/status.json", "recipe-tests/report/game.json", "recipe-tests/report/compare.json", "lab/status.json", "favorites/forward.json",
                 "maker/results.json", "discovery/brief.json", "discovery/rounds.json", "analysts/index.json", "recipe-tests/report/accounts.json", "lab-inbox/plan.json",
                 "price-history/status.json", "value/results.json", "value/now.json", "value/recipes/build_up.json", "comparisons/results.json", "quiet/results.json"):
        for broken in ("{", "[]", "null", "{}"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(broken)
            for address in ("/", "/compare", "/compare/fair", "/compare/everything", "/compare/favorites", "/compare/value", "/compare/value/build_up", "/compare/wait", "/games", "/research", "/settings"):
                assert client.get(address).status_code == 200, (name, broken, address)
        (folder / name).unlink()


def test_signed_out_visitors_reach_nothing(full):
    app, _ = full
    client = app.test_client()
    seen = 0
    for rule in app.url_map.iter_rules():
        address = rule.rule.replace("<mark>", "x").replace("<ticker>", "KXBTC15M-26DEC212100-00")
        address = re.sub(r"<[^>]+>", "x", address)
        if address in ("/login", "/healthz", "/favicon.ico") or address.startswith("/static/"):
            continue
        for method in rule.methods & {"GET", "POST"}:
            reply = client.open(address, method=method, json={} if method == "POST" else None)
            if address.startswith("/api/"):
                assert reply.status_code == 401 and reply.get_json() == {"error": "authentication_required"}, address
            else:
                assert reply.status_code == 302 and reply.headers["Location"].startswith("/login"), address
            seen += 1
    assert seen > 30
    assert client.get("/healthz").get_json() == {"ok": True}
    assert client.get("/anything-else").status_code == 302


def test_sign_in_goes_back_to_the_page_asked_for(full):
    client = full[0].test_client()
    first = client.get("/compare/fair?period=week")
    page = client.get(first.headers["Location"])
    assert 'name="next" value="/compare/fair?period=week"' in page.get_data(as_text=True)
    done = client.post("/login", data=dict(username="owner", password=PASSWORD, csrf_token=token(page), next="/compare/fair?period=week"))
    assert done.headers["Location"] == "/compare/fair?period=week"
    assert "HttpOnly" in done.headers["Set-Cookie"] and "SameSite=Lax" in done.headers["Set-Cookie"]


@pytest.mark.parametrize("value", [None, "", "https://bad.example", "//bad.example", "/\\bad.example", "/login", "/logout", "/api/game", "/a\r\nSet-Cookie: x", "/" + "a" * 400,
                                   "javascript:alert(1)", "/%2f%2fbad.example", "/x//bad.example/../"])
def test_only_our_own_pages_are_followed_after_sign_in(value):
    assert safe_next(value) == "/"


@pytest.mark.parametrize("value", ["/compare", "/tests/new?from=" + TEST, "/games/KXBTC15M-26DEC212100-00", "/research?day=2026-12-20"])
def test_our_own_pages_are_kept(value):
    assert safe_next(value) == value


def test_lockout_is_per_visitor_behind_the_proxy(tmp_path):
    app, store = make(tmp_path, trusted_proxy_count=1, trusted_proxy="127.0.0.1")
    visitor = lambda ip: dict(headers={"X-Forwarded-For": ip}, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    try:
        bad, good = app.test_client(), app.test_client()
        codes = [sign_in(bad, "wrong-password-here", **visitor("203.0.113.5")).status_code for _ in range(12)]
        assert codes[0] == 401 and codes[-1] == 429
        assert sign_in(bad, **visitor("203.0.113.5")).status_code == 429  # Even with the right password.
        assert sign_in(good, **visitor("203.0.113.9")).status_code == 302
        # A visitor who does not come through the proxy cannot borrow a new address for each try.
        direct = lambda n: dict(headers={"X-Forwarded-For": f"203.0.113.{100 + n}"}, environ_overrides={"REMOTE_ADDR": "198.51.100.4"})
        codes = [sign_in(app.test_client(), "wrong-password-here", **direct(n)).status_code for n in range(12)]
        assert codes[0] == 401 and codes[-1] == 429 and sign_in(app.test_client(), **direct(50)).status_code == 429
        # Nor lock out the address it named.
        assert sign_in(app.test_client(), **visitor("203.0.113.105")).status_code == 302
    finally:
        store.close()


def test_forms_and_buttons_need_the_page_token(client):
    assert client.post("/login", data=dict(username="owner", password=PASSWORD, csrf_token="0" * 48)).status_code in (302, 403)
    fresh = client.application.test_client()
    assert fresh.post("/login", data=dict(username="owner", password=PASSWORD, csrf_token="0" * 48)).status_code == 403
    assert client.post("/logout", data=dict(csrf_token="nope")).status_code == 403
    assert client.post("/look", data=dict(look="dark", csrf_token="nope")).status_code == 403
    setup = dict(slots=[dict(key="settle", cash="100", size=5)], cap="6", days=1)
    for address, body in (("/api/tests", dict(setup, id="c" * 24)), (f"/api/tests/{TEST}/stop", {}), ("/api/practice/lab", {"finish": "x"}),
                          ("/api/practice/analysts/switch", {"target": "all", "on": False, "revision": 0})):
        assert client.post(address, json=body).status_code == 403, address
    assert client.get("/").status_code == 200


def button(client):
    return {"X-Practice-CSRF": re.search(r'data-token="([^"]+)"', client.get("/").get_data(as_text=True)).group(1)}


def test_start_and_stop_go_through_the_mailbox(client, full):
    folder, now = full[1] / "recipe-tests", utc_now()
    status = json.loads((folder / "report/status.json").read_text())
    atomic(folder / "report/status.json", dict(status, at=utc_iso(now)))
    setup = dict(slots=[dict(key="settle", cash="100", size=5)], cap="6", days=1)
    see = client.post("/api/tests/preview", json=setup)
    assert see.status_code == 200 and "4.7" in see.get_data(as_text=True)
    wrong = client.post("/api/tests/preview", json=dict(setup, slots=[dict(key="settle", cash="100", size=500)]))
    assert wrong.status_code == 400 and wrong.get_json()["field"]
    done = client.post("/api/tests", json=dict(setup, id="c" * 24), headers=button(client))
    assert done.status_code == 202 and done.get_json()["address"] == "/tests/" + "c" * 24
    assert (folder / "inbox" / ("c" * 24 + ".json")).is_file()
    again = client.post("/api/tests", json=dict(setup, id="c" * 24), headers=button(client))
    assert again.status_code == 202 and len(list((folder / "inbox").glob("c*.json"))) == 1
    stop = client.post(f"/api/tests/{TEST}/stop", json={}, headers=button(client))
    assert stop.status_code == 202 and stop.get_json()["end"]
    for bad in ("[]", "null", '{"id": 5}', "x"):
        assert client.post("/api/tests", data=bad, content_type="application/json", headers=button(client)).status_code == 400
    assert client.post("/api/tests", data="x" * 20_000, content_type="application/json", headers=button(client)).status_code in (400, 413)


def test_look_is_remembered_and_sign_out_ends_the_session(full):
    client = full[0].test_client()
    sign_in(client)
    page = client.get("/settings")
    assert 'data-look="light"' in page.get_data(as_text=True)
    assert client.post("/look", data=dict(look="dark", back="/settings", csrf_token=token(page))).headers["Location"] == "/settings"
    assert 'data-look="dark"' in client.get("/settings").get_data(as_text=True)
    assert client.post("/logout", data=dict(csrf_token=token(page))).status_code == 302
    assert client.get("/").status_code == 302


def test_headers_and_files(client):
    page = client.get("/")
    policy = page.headers["Content-Security-Policy"]
    assert "script-src 'self'" in policy and "unsafe" not in policy
    assert page.headers["X-Frame-Options"] == "DENY" and page.headers["X-Content-Type-Options"] == "nosniff" and page.headers["Cache-Control"] == "no-store"
    names = set(re.findall(r'(?:href|src)="(/static/[^"]+)"', page.get_data(as_text=True)))
    assert any(n.endswith("site.css") for n in names)
    outside = client.application.test_client()
    for name in names:
        file = outside.get(name)
        assert file.status_code == 200, name
        if name.count("/") == 3:
            assert "immutable" in file.headers["Cache-Control"]
            moved = outside.get("/static/older/" + name.rsplit("/", 1)[1])
            assert moved.status_code == 302 and moved.headers["Location"] == name
    for name in ("/static/practice.js", "/static/x/..%2fapp.py", "/static/x/nothing.js", "/static/x/%2e%2e/app.py"):
        assert outside.get(name).status_code == 404, name


def test_the_site_refuses_a_kalshi_key_and_never_opens_the_recorder(tmp_path):
    with pytest.raises(SystemExit):
        make(tmp_path, kalshi_api_key_id="sample")
    app, store = make(tmp_path)
    store.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["site"]


def test_unknown_addresses_are_plain_404s(client):
    for address in ("/tests/zzz", "/tests/" + "9" * 24, "/compare/recipes/nothing", "/games/nothing", "/games/KXBTC15M-26DEC212107-07", "/compare/favorites/x/y", "/practice"):
        page = client.get(address)
        assert page.status_code == 404 and "That page isn&#39;t here" in page.get_data(as_text=True).replace("'", "&#39;"), address
    assert client.get("/api/nothing").get_json() == {"error": "Nothing is here."}


# The current game

def test_live_prices_disappear_when_they_are_old(empty):
    client, folder = empty
    now = utc_now()
    ms = lambda back: int((now - timedelta(seconds=back)).timestamp() * 1000)
    opened = now - timedelta(minutes=4)

    (folder / "recipe-tests/report").mkdir(parents=True)

    def show(quote_age, price_age, page_age=0):
        atomic(folder / "recipe-tests/report/game.json", dict(
            at=utc_iso(now - timedelta(seconds=page_age)), now=ms(page_age), market=dict(ticker="KXBTC15M-26DEC212100-00", open=int(opened.timestamp() * 1000), close=int((opened + timedelta(minutes=15)).timestamp() * 1000), target="87000"),
            quote=dict(at=ms(quote_age), yes=".61", no=".40"), price=dict(at=ms(price_age), value="87010.00"), points=[[ms(9), 87001.0], [ms(3), 87010.0]]))
        return client.get("/api/game").get_json()
    good = show(1, 1)
    assert good["fresh"] and good["quote"] and good["price"]
    old = show(7, 1)
    assert not old["fresh"] and old["quote"] is None and old["price"]
    assert show(1, 30)["price"] is None
    assert not show(1, 1, page_age=60)["online"]
    assert len(client.get(f"/api/game?since={ms(5)}").get_json()["points"]) <= 1


# Words

def test_every_recipe_and_code_has_words():
    names = [words.name(k) for k in rules.RECIPES]
    assert len(set(names)) == len(names) == 4
    for key in rules.RECIPES:
        assert words.name(key) != key and "·" not in words.name(key)
        assert words.rule(key).startswith("From minute") and "None" not in words.rule(key)
        for code in engine.LOOKS:
            for now in (True, False):
                text = words.look(key, dict(code=code, side="yes", ask=".62"), now)
                assert text.endswith(".") and "None" not in text
        assert words.look(key, dict(code="price", side=None, ask=None)) == "Nobody was selling."
    # A saved test can hold a recipe that is gone. It never gets another recipe's name, limits or start.
    assert words.name("lower_settle") == "Removed recipe" and words.look("lower_settle", dict(code="price", side="yes", ask=".62")) == "No price fit this recipe."
    assert words.look("lower_settle", dict(code="early")) == "The price never settled in time."
    assert set(words.LOOKS) | {"early", "price"} == set(engine.LOOKS)


def test_results_always_come_with_a_word():
    assert [words.result(v) for v in ("1.50", "-2", "0", None, "nan", "junk")] == ["Made $1.50", "Lost $2.00", "Even", "Unknown", "Unknown", "Unknown"]
    assert words.money(".0041") == "$0.0041" and words.money("-1234.5") == "−$1,234.50" and words.money("0") == "$0.00"
    assert words.cents(".95") == "95¢" and words.cents(".905") == "90.5¢"
    assert words.count(1, "game") == "1 game" and words.count("1200", "game") == "1,200 games"


def test_one_game_in_one_sentence():
    sent = dict(side="yes", limit=".95")
    held = dict(state="held", side="yes", qty="5", price=".95", cost="4.7667", received="0", signal=sent)
    assert words.event("settle", 5, held, live=True) == "Bought 5 Up at 95¢. Waiting for the result. It makes $0.23 if Up wins and loses $4.77 if not."
    won = dict(held, state="closed", received="5", net=".2333", reason="market_settlement")
    assert words.event("settle", 5, won) == "Bought 5 Up at 95¢. Up won. Made $0.23 after fees."
    assert "(wanted 5)" in words.event("settle", 5, dict(won, qty="3", tried="5"))
    assert words.event("settle", 5, dict(state="cap", signal=sent), cap="4") == "Skipped. Up looked right at 95¢, but that would go over the $4.00 game limit."
    assert "stays spent" in words.event("settle", 5, dict(held, state="unknown", reason="unconfirmed_result"))
    assert words.event("settle", 5, dict(state="skip", look=dict(code="restart"))) == "Skipped."
    assert "No money was used" in words.event("settle", 5, dict(state="unknown"))


def test_a_partial_sale_never_overstates_the_win_or_the_winner():
    held = dict(state="held", side="yes", qty="5", left="3", price=".92", cost="4.6258", received="1.90")
    assert words.event("no_stop", 5, held, live=True) == "Bought 5 Up at 92¢. Sold 2 early. Waiting for the result. It makes $0.27 if Up wins and loses $2.73 if not."
    ahead = dict(held, received="4.80", left="1")
    assert words.event("no_stop", 5, ahead, live=True).endswith("It makes $1.17 if Up wins and makes $0.17 if not.")
    lost = dict(held, state="closed", left="0", won=False, net="-2.7258", reason="market_settlement")
    assert "Up lost. Lost $2.73" in words.event("no_stop", 5, lost)
    assert "Up won." in words.event("no_stop", 5, dict(lost, won=True, received="4.90", net=".2742"))
    fair = {k: v for k, v in lost.items() if k != "won"}  # The Fair test does not save who won.
    assert "The game ended. Lost" in words.event("no_stop", 5, fair)


def saved_test(folder, e, cash="95.3742", ticker=None):
    now = utc_now()
    plan = rules.freeze(rules.settings(dict(slots=[dict(key="settle", cash="100", size=5)], cap=None, days=1)), "d" * 24, now - timedelta(minutes=40))
    slot = dict(cash=cash, reserve="0", held="0", state="holding", failed=False, event=e, seeing=None)
    row = dict(id=plan["id"], state="running", finished=False, plan=plan, end=plan["end"], ticker=ticker, counts=True, slots=[slot])
    atomic(folder / "recipe-tests/report/status.json", dict(at=utc_iso(now), rules=rules.RULES, ticker=ticker, tests=[row]))
    return plan


def test_money_left_counts_this_games_buy_once(empty):
    client, folder = empty
    (folder / "recipe-tests/report").mkdir(parents=True)
    now = utc_now()
    close = boundary(now) + PERIOD
    e = dict(state="held", at=utc_iso(now), filled=utc_iso(now), side="yes", limit=".92", qty="5", left="5", won=None, tried="5", price=".92", cost="4.6258", fee=".0258", received="0", net=None)
    plan = saved_test(folder, e, ticker=ticker_for(close))
    page = client.get(f"/tests/{plan['id']}").get_data(as_text=True)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))
    assert "Money left $95.37 of $100.00" in text and "Bought 5 contracts" in text and "Fees $0.03" in text and "0 of 0 trades" in text
    # Once the report has this game, nothing is added a second time.
    view = client.application.extensions["paper"]
    saved = dict(net="0", tried="5", qty="5", fees=".0258", price=".92", drop="0", locked="0", wins=0, finished=0)
    raw = dict(id=plan["id"], plan=plan)
    assert view.facts(raw, 0, None, e)["qty"] == 5
    (folder / "recipe-tests/report" / plan["id"]).mkdir()
    day = utc_iso(close)[:10]
    atomic(folder / "recipe-tests/report" / plan["id"] / f"games-{day}.json", {ticker_for(close): dict(end=utc_iso(close), gap=False, issue=None, slots=[e])})
    assert view.facts(raw, 0, saved, e)["qty"] == 5 and view.facts(raw, 0, saved, e)["net"] == 0
    done = dict(e, state="closed", net=".3742")
    assert view.facts(raw, 0, saved, done)["net"] == D(".3742") and view.facts(raw, 0, saved, done)["wins"] == 1
    # The chart shows only buys from its own game.
    assert len(view.marks(ticker_for(close))) == 1 and not view.marks(ticker_for(close + PERIOD))


def test_a_new_fair_test_never_shows_an_older_one(empty):
    client, folder = empty
    for name in ("lab", "lab-inbox"):
        (folder / name).mkdir()
    old, new = "a" * 24, "b" * 24
    plan = lambda i: dict(id=i, start="2026-12-01T00:00:00Z", end="2026-12-08T00:00:00Z", days=7, challenger="settle", baseline="no_stop", created="2026-12-01T00:00:00Z")
    status = dict(at=utc_iso(utc_now()), rules=lab_plan.RULES, id=old, finished=True, runs=[plan(old)])
    atomic(folder / "lab/status.json", status)
    atomic(folder / "lab-inbox/plan.json", plan(new))
    view = client.application.extensions["paper"]
    seen = view.fair(new, None, None)
    assert seen["run"] == new and seen["waits"] and seen["board"] is None
    page = client.get(f"/compare/fair?run={new}").get_data(as_text=True)
    assert "Your Fair test is saved" in page and 'id="real"' not in page and 'data-whole=""' in page
    atomic(folder / "lab/status.json", dict(status, id=new, runs=[plan(new), plan(old)]))
    assert view.fair(new, None, None)["waits"]  # The worker knows it, but has no results yet.
    assert view.fair("c" * 24, None, None)["run"] == new


def test_places_need_two_and_a_loser_never_speaks_for_all(empty):
    client, folder = empty
    (folder / "recipe-tests/report").mkdir(parents=True)
    row = lambda key, net, trades: dict(key=key, net=net, trades=trades, wins=0, worst="-4")

    def show(*rows):
        window = dict(start=utc_iso(utc_now()), games=96, counted=50, missing=[], rows=list(rows))
        atomic(folder / "recipe-tests/report/compare.json", dict(at=utc_iso(utc_now()), through=utc_iso(utc_now()), bar=dict(day=10, week=50, all=50),
               windows=dict(day=window, week=window, all=window)))
        return client.application.extensions["paper"].compare("day")
    one = show(row("settle", "3", 12), row("no_stop", "5", 2))
    assert one["headline"] == "Too early to compare" and not any(r.get("place") for r in one["rows"])
    two = show(row("settle", "-3", 12), row("no_stop", "-5", 12), row("hold", "9", 2))
    assert two["headline"].startswith("No ranked recipe made money") and [r.get("place") for r in two["rows"]] == [1, 2, None]
    assert "Worst trade" in client.get("/compare").get_data(as_text=True)


def test_a_fair_test_ranks_ties_together_and_shows_money_with_no_result(full, empty):
    client, folder = empty
    shutil.copytree(full[1] / "lab", folder / "lab")
    status = json.loads((folder / "lab/status.json").read_text())
    run = next(p["id"] for p in status["runs"] if (folder / "lab" / p["id"] / "scores.json").exists())
    path = folder / "lab" / run / "scores.json"
    board = json.loads(path.read_text())
    view = client.application.extensions["paper"]

    def show(**nets):
        for key in (r["key"] for r in board["catalog"]):
            board["scores"][key]["all"].update(rounds=672, known=672, clean_trades=60 if key in nets else 0, net=nets.get(key, "99"))
        board["scores"]["slot1"]["all"].update(net="0", locked="4.6258")
        board["scores"]["settle"]["all"]["locked"] = "4.6258"
        atomic(path, board)
        return {r["key"]: r.get("place") for r in view.fair(run, "all", None)["rows"] if r["status"] == "ready"}
    assert show(settle="5", no_stop="5", hold="2") == {"settle": 1, "no_stop": 1, "hold": 3}
    assert show(settle="5") == {"settle": None}
    page = client.get(f"/compare/fair?run={run}&period=all").get_data(as_text=True)
    assert "Another $4.63 was spent on trades whose results never arrived" in page and page.count("$4.63 more spent, result unknown") == 2


def test_the_fair_start_button_comes_back_by_itself(full):
    client = full[0].test_client()
    sign_in(client)
    page = client.get("/compare/fair").get_data(as_text=True)
    # Both parts refresh while the page is open, so a finished test frees the button.
    assert re.search(r'id="fair-ready" data-live', page) and re.search(r'id="fair-go" data-live><button class="act" id="fair-start"', page)


def test_the_preview_asks_for_enough_money(client):
    head = {"X-Practice-CSRF": re.search(r'data-token="([a-f0-9]+)"', client.get("/tests/new").get_data(as_text=True)).group(1)}
    show = lambda key, cash, size, cap=None: client.post("/api/tests/preview", json=dict(slots=[dict(key=key, cash=cash, size=size)], cap=cap, days=1), headers=head).get_json()["slots"][0]
    assert "needs $0.97, more than this slot's $0.96" in show("settle", "0.96", 1)["outcome"]
    assert "needs $0.97, over the $0.96 game limit" in show("settle", "5", 1, "0.96")["outcome"]
    assert not show("settle", "0.97", 1)["skip"]


def test_a_wallet_that_cannot_be_opened_says_so(empty):
    client, folder = empty
    (folder / "recipe-tests/report").mkdir(parents=True)
    (folder / "recipe-tests/inbox").mkdir()
    now = utc_now()
    plan = rules.freeze(rules.settings(dict(slots=[dict(key="settle", cash="100", size=5)], cap=None, days=1)), "e" * 24, now)
    atomic(folder / "recipe-tests/inbox" / f"{plan['id']}.json", plan)
    atomic(folder / "recipe-tests/report/status.json", dict(at=utc_iso(now), rules=rules.RULES, ticker=None, quote=None, tests=[], unopened=[plan["id"]]))
    for address in ("/", f"/tests/{plan['id']}"):
        page = client.get(address).get_data(as_text=True)
        assert "saved wallet can&#39;t be opened" in page and ">None<" not in page, address
    assert "1 saved test can&#39;t be opened" in client.get("/settings").get_data(as_text=True)


@pytest.mark.parametrize("age,more,mark,says", [
    (None, {}, "Unknown", "It is not installed here, or it has not reported yet."),
    (0, dict(state="Up to date.", saved=1204, waiting=0), "OK", "Up to date. 1,204 games done, none waiting."),
    (100, dict(state="Paused, because less than 2 GB is free", saved=1, waiting=1350), "OK", "Paused, because less than 2 GB is free. 1 game done, 1,350 still waiting."),
    (0, dict(state=None, saved="many"), "OK", "Working."),
    (125, dict(state="Up to date", saved=5, waiting=0), "Problem", "Stopped reporting 2 minutes ago. Saved games stay.")])
def test_settings_say_how_far_price_history_is(empty, age, more, mark, says):
    client, folder = empty
    if age is not None:
        (folder / "price-history").mkdir()
        atomic(folder / "price-history/status.json", dict(more, at=utc_iso(utc_now() - timedelta(seconds=age))))
    page = client.get("/settings").get_data(as_text=True)
    shown = re.search(r'<b>Price history</b><span class="\w+">(\w+)</span><p>([^<]+)</p>', page).groups()
    assert shown == (mark, says)


def test_a_test_that_cannot_open_can_still_be_stopped(empty):
    client, folder = empty
    inbox, report = folder / "recipe-tests/inbox", folder / "recipe-tests/report"
    for path in (inbox, report):
        path.mkdir(parents=True)
    now = utc_now()
    plan = rules.freeze(rules.settings(dict(slots=[dict(key="no_stop", cash="100", size=5)], cap=None, days=1)), "e" * 24, now)
    atomic(inbox / f"{plan['id']}.json", plan)
    atomic(report / "status.json", dict(at=utc_iso(now), rules=rules.RULES, ticker=None, quote=None, tests=[], unopened=[plan["id"]]))
    address = f"/tests/{plan['id']}"
    page = client.get(address).get_data(as_text=True)
    assert 'id="stop"' in page and "Your stop is saved" not in page
    assert "Aim for 3%" in page and f'href="/round?test={plan["id"]}"' in page
    assert f'data-watch="{plan["id"]}"' in client.get(f"/round?test={plan['id']}").get_data(as_text=True)
    assert "data-watch" not in client.get("/round?test=..%2Fx").get_data(as_text=True)
    # Its last report leaves out an open trade, so $100.00 would be a guess.
    (report / plan["id"]).mkdir()
    row = dict(net="0", tried="5", qty="5", fees=".02", price=".92", drop="0", locked="0", wins=0, finished=0, reasons=dict(held=1, unknown=1, miss=2))
    atomic(report / plan["id"] / "result.json", dict(id=plan["id"], plan=plan, slots=[row], issues={}, missed=0, played=1, finished=False, interrupted=False, end=plan["end"]))
    for where in (address, "/"):
        page = client.get(where).get_data(as_text=True)
        assert "Money left unknown until the wallet opens. It started with $100.00" in page and "$100.00 left" not in page, where
    page = client.get(address).get_data(as_text=True)
    assert "Tried, none left, 2 games" in page and "Result unknown" not in page and "Worst drop, completed games" in page
    rules.request_stop(inbox, report, plan["id"])
    page = client.get(address).get_data(as_text=True)
    assert 'id="stop"' not in page and "Your stop is saved" in page


def test_todays_games_follow_the_owners_day(empty, monkeypatch):
    client, folder = empty
    from kalshi_btc_lab.site import views
    from kalshi_btc_lab.time_utils import parse_utc
    evening = parse_utc("2026-12-20T00:30:00Z")  # 4:30 PM on December 19 in Los Angeles.
    monkeypatch.setattr(views, "utc_now", lambda: evening)
    key = "e" * 24
    (folder / "recipe-tests/report" / key).mkdir(parents=True)
    (folder / "recipe-tests/inbox").mkdir()
    atomic(folder / "recipe-tests/inbox" / f"{key}.json", rules.freeze(rules.settings(dict(slots=[dict(key="settle", cash="100", size=5)], cap=None, days=1)), key, evening))
    ends = [parse_utc(t) for t in ("2026-12-20T00:15:00Z", "2026-12-19T17:00:00Z", "2026-12-19T07:45:00Z")]
    for day in ("2026-12-20", "2026-12-19"):
        atomic(folder / "recipe-tests/report" / key / f"games-{day}.json", {ticker_for(e): dict(end=utc_iso(e), gap=False, issue=None, slots=[dict(state="skip", signal=None, end=utc_iso(e), gap=False)]) for e in ends if utc_iso(e)[:10] == day})
    page = client.get("/games").get_data(as_text=True)
    assert [f"/games/{ticker_for(e)}" in page for e in ends] == [True, True, False]


def test_an_order_to_sell_never_reads_like_another_buy():
    e = dict(state="pending", side="yes", limit=".92", tried="5", qty="0", price=None)
    assert words.event("no_stop", 5, e, live=True) == "Order sent for Up at up to 92¢. Waiting to hear back."
    assert words.event("no_stop", 5, dict(e, qty="5", price=".92"), live=True) == "Bought 5 Up at 92¢. Trying to sell. Waiting to hear back."


def test_analyst_sentences_all_have_plain_words():
    jargon = re.compile(r"\b(challenger|benchmark|markets?|rounds?|paired|net|stress copy|first frame|settlement)\b", re.I)
    claims = [t for c in (*said.CAUSES.values(), *said.LIMITS.values()) for t in (c.title, c.text)]
    lines = [*claims, *said.CHECKS.values(), *said.MECHANISMS.values(), *said.EXPECTATIONS.values(), *said.FALSIFIERS.values(), *said.VERDICT_LABELS.values(), *said.VERDICTS.values(),
             *said.DECISIONS.values(), *filter(None, said.EXTRAS.values()), *[f.label for f in said.FIELDS.values()], *said.WINDOWS.values(),
             *[t for r in said.REVIEW_REASONS.values() for t in r.values()]]
    for line in lines:
        assert plain(line) and not jargon.search(plain(line)), (line, plain(line))
    field = said.FIELDS["quality.clean"]
    assert plain(f"{field.label} · 80 of 96 · {said.WINDOWS[field.window]}") == "Games with clean prices: 80 of 96 (last 96 games)"


# Calling a winner

def board(**changes):
    plan = dict(start="2026-12-01T00:00:00Z", end="2026-12-08T00:00:00Z", days=7, challenger="settle", baseline="no_stop")
    base = dict(plan=plan, finished=True, actual_end=plan["end"], rounds=672, challenge=dict(known=640, both=60, left=5, right=4, delta="8.10"))
    for key, value in changes.items():
        base[key] = dict(base[key], **value) if isinstance(value, dict) else value
    return Views.verdict(base)["title"]


def test_a_winner_needs_everything():
    assert board() == "Wait for the result won this test"
    assert board(challenge=dict(delta="-1")) == "Aim for 3%, no loss limit won this test"
    assert board(challenge=dict(delta="0")) == "It's a tie"
    for change in (dict(interrupted=True), dict(actual_end="2026-12-05T00:00:00Z"), dict(actual_end="2026-12-01T00:00:00Z"), dict(plan=dict(days=1)), dict(finished=False),
                   dict(challenge=dict(known=600)), dict(challenge=dict(both=40)), dict(challenge=dict(known=0, both=0, left=0, right=0, delta="0"))):
        assert board(**change).startswith("No winner"), change


# Recipes that are gone

def test_a_finished_test_still_opens_after_its_recipe_is_gone(empty):
    client, folder = empty
    home = site_demo.past(folder, utc_now(), {site_demo.DONE: (30, dict(slots=[dict(key="no_stop", cash="100", size=5), dict(key="settle", cash="100", size=5)], cap="12", days=1))}) and folder / "recipe-tests"
    before = client.get(f"/tests/{site_demo.DONE}").get_data(as_text=True)
    site_demo.older(folder)
    shutil.rmtree(home / "report" / site_demo.DONE)
    (home / "inbox" / f"{site_demo.DONE}.json").unlink()
    atomic(home / "report/status.json", dict(at=utc_iso(utc_now()), rules=rules.RULES, ticker=None, quote=None, tests=[]))
    page = client.get(f"/tests/{site_demo.OLD}")
    text = page.get_data(as_text=True)
    assert page.status_code == 200 and "Removed recipe" in text and "Wait for the result" in text and "lower_settle" not in text
    assert "This recipe is no longer in the app." in text and "Run again" in before and "Run again" not in text
    # Its games and money are still there.
    money = lambda page: re.findall(r"(?:Made|Lost) \$[0-9.,]+", page)
    assert money(text) and money(text) == money(before)
    for address in ("/", "/tests/new?from=" + site_demo.OLD, "/games", "/compare", "/settings"):
        page = client.get(address)
        assert page.status_code == 200 and "lower_settle" not in page.get_data(as_text=True), address
    # The form for a new test offers only recipes that exist.
    offered = set(re.findall(r'<option value="(\w+)"', client.get("/tests/new?from=" + site_demo.OLD).get_data(as_text=True)))
    assert set(rules.RECIPES) <= offered and "lower_settle" not in offered


def test_an_old_fair_test_still_opens_after_its_recipe_is_gone(client, full):
    runs = json.loads((full[1] / "lab/status.json").read_text())["runs"]
    assert [p["baseline"] for p in runs] == ["no_stop", "no_stop", "lower_settle"]
    for period in ("day", "week", "all"):
        page = client.get(f"/compare/fair?run={runs[-1]['id']}&period={period}")
        text = page.get_data(as_text=True)
        assert page.status_code == 200 and "Removed recipe" in text and "Wait for the result against Removed recipe" in text and "lower_settle" not in text
        # The ranking keeps the recipes that still exist, and the slots keep what they made.
        assert client.get(f"/compare/fair?run={runs[-1]['id']}&detail=slot2").status_code == 200


def test_totals_saved_by_the_version_before_say_that_new_ones_are_coming(empty):
    client, folder = empty
    (folder / "recipe-tests/report").mkdir(parents=True)
    now = utc_iso(utc_now())
    window = dict(start=now, games=96, counted=50, missing=3, rows=[dict(key="lower_settle", net="1", trades=12, wins=9, worst="-4")])
    atomic(folder / "recipe-tests/report/compare.json", dict(at=now, through=now, bar=dict(day=10, week=50, all=50), original=None,
           lists=[dict(kind="recipes", money=2000, windows=dict(day=window, week=window, all=window))]))
    for address in ("/", "/compare", "/compare/recipes/settle", "/compare/everything"):
        assert client.get(address).status_code == 200, address
    assert "No totals" in client.get("/compare").get_data(as_text=True) or "no totals" in client.get("/compare").get_data(as_text=True)


# Cheap leaders

def test_the_cheap_leaders_page_ranks_all_seventeen(client):
    text = client.get("/compare/value").get_data(as_text=True)
    table = text.split("<tbody>")[1].split("</tbody>")[0]
    found = re.findall(r'<a href="/compare/value/(\w+)">([^<]+)</a>', table)
    assert sorted(k for k, _ in found) == sorted(VALUE) and all(words.name(k) == name for k, name in found)
    for name, meaning in (*value_words.REASONS.values(), *value_words.CHECKS.values()):
        assert f"<b>{name}.</b>" in text and html.escape(meaning, quote=False) in text.replace("&#39;", "'"), name
    assert "The app judged" in text and "accounts trust the same estimate" in text
    for key in VALUE:
        page = client.get(f"/compare/value/{key}")
        text = page.get_data(as_text=True)
        assert page.status_code == 200 and words.name(key) in text and "Undefined" not in text, key
    assert client.get("/compare/value/nothing").status_code == 404


def test_a_cheap_leader_shows_every_purchase_of_a_game(client, full):
    saved = json.loads((full[1] / "value/recipes/build_up.json").read_text())
    text = client.get("/compare/value/build_up").get_data(as_text=True)
    several = next(g for g in saved["rows"][:40] if len(g["buys"]) > 1)
    row = next(part for part in text.split("<li>") if several["ticker"] in part)
    assert row.count("<p class=\"soft\">Minute ") == len(several["buys"]) and f"Bought {several['quantity']} " in row
    assert text.count('<li><a class="when"') == 40 < saved["total"] and f"The newest 40 of {saved['total']} that qualified." in text


def test_cheap_leaders_say_what_happens_in_the_running_game(client, full):
    folder, path = full[1], full[1] / "value/now.json"
    results = json.loads((folder / "value/results.json").read_text())
    now = utc_now()
    atomic(folder / "value/results.json", dict(results, at=utc_iso(now)))
    saved = json.loads((folder / "value/recipes/yardstick.json").read_text())["rows"][-1]["buys"][0]["facts"]
    told = dict(rules="x", at=utc_iso(now), told=utc_iso(now), ticker="t", open=utc_iso(now), close=utc_iso(now + timedelta(minutes=9)), minute=6, reason=None, facts=saved, limit="0.9", wants={"yardstick": "0.015"})
    before = path.read_text() if path.exists() else None
    try:
        atomic(path, told)
        text = client.get("/compare/value").get_data(as_text=True)
        assert "This game, after minute 6" in text and "These rules fit now: Yardstick." in text and "That is cheap." in text
        atomic(path, dict(told, facts=None, reason="book_stale", wants={}, limit=None))
        text = client.get("/compare/value").get_data(as_text=True)
        assert "This minute could not be judged. " + value_words.SKIPS["book_stale"] in text.replace("&#39;", "'") and "Unknown reason" not in text
        # A finished game is no news, and neither is anything from a worker that stopped.
        atomic(path, dict(told, close=utc_iso(now - timedelta(seconds=1))))
        assert "This game, after minute" not in client.get("/compare/value").get_data(as_text=True)
        atomic(path, told)
        atomic(folder / "value/results.json", dict(results, at=utc_iso(now - timedelta(minutes=5))))
        text = client.get("/compare/value").get_data(as_text=True)
        assert "This stopped updating" in text and "This game, after minute" not in text
    finally:
        atomic(folder / "value/results.json", dict(results, at=utc_iso(utc_now())))
        path.unlink() if before is None else path.write_text(before)


def test_failed_games_link_to_their_own_page(client):
    page = client.get("/games").get_data(as_text=True)
    links = set(re.findall(r'class="when" href="(/games/KXBTC15M-[^"]+)"', page))
    assert len(links) >= 14
    for link in links:
        found = client.get(link)
        assert found.status_code == 200 and "This game failed." in found.get_data(as_text=True)


def test_game_names_follow_new_york_time_through_both_clock_changes():
    for stamp in ("2026-07-04T16:15:00Z", "2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z", "2027-03-14T07:15:00Z", "2026-12-21T17:00:00Z"):
        close = files.parse_utc(stamp)
        assert files.close_of(files.ticker_for(close)) is not None
    assert files.ticker_for(files.parse_utc("2026-12-21T17:00:00Z")) == "KXBTC15M-26DEC211200-00"
    assert files.close_of("KXBTC15M-26DEC211200-00") == files.parse_utc("2026-12-21T17:00:00Z")
