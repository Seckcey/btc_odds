"""The current game and the recipe comparison, read from made-up files without disturbing whoever writes them."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json
import sqlite3
import threading
import time

import pytest

from kalshi_btc_lab.lab_plan import ALL
from kalshi_btc_lab.recipe_tests import compare as totals
from kalshi_btc_lab.recipe_tests.game import Board, good
from kalshi_btc_lab.recipe_tests.worker import Totals
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso

from test_quiet_trials import OPEN
from test_recipe_tests import END, T, recorder  # noqa: F401

NOW = OPEN + timedelta(minutes=5)


def quote(now=NOW, **changes):
    return dict(dict(ticker=T, open=utc_iso(OPEN), close=utc_iso(END), stamp=utc_iso(now), exchange_ms=int(now.timestamp() * 1000), fee="1",
                     bids=dict(yes=[["0.90", "5"], ["0.95", "5"]], no=[["0.04", "9"]])), **changes)


def index(root, second, value, delay=.4, average=None):
    at = OPEN + timedelta(seconds=second)
    with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as db, db:
        db.execute("INSERT INTO brti_observations(index_id,source_ts_ms,received_at_utc,value,avg_60s_value,avg_60s_window_size,channel,raw_json) "
                   "VALUES('BRTI',?,?,?,?,60,'cfbenchmarks_value','{}')",
                   (int(at.timestamp() * 1000), utc_iso(at + timedelta(seconds=delay)), str(value), average))


@pytest.mark.parametrize("change,ok", [
    ({}, True), (dict(fee="2"), True), (dict(gap=True), False), (dict(stamp=utc_iso(NOW - timedelta(seconds=1.6))), False),
    (dict(exchange_ms=int(NOW.timestamp() * 1000) - 1600), False), (dict(exchange_ms=int(NOW.timestamp() * 1000) + 400), False),
    (dict(stamp=utc_iso(NOW + timedelta(seconds=1))), False), (dict(close=utc_iso(END + timedelta(minutes=15))), False), (dict(ticker="ETH"), False)])
def test_good_price_is_lives_rule_without_the_fee(change, ok):
    from apex_live.desk import fresh
    q = quote(**change)
    assert good(q, NOW) is ok
    if "gap" not in change and "fee" not in change:
        assert bool(fresh(q, NOW)) is ok


@pytest.fixture
def board(tmp_path, recorder):
    root, add = recorder
    (root / "quiet/prices").mkdir(parents=True)
    out = tmp_path / "out"
    out.mkdir()
    add(T, OPEN)
    with closing(Board(root, out)) as board:
        yield root, add, board


def put(root, q):
    (root / "quiet/prices/quote.json").write_text(json.dumps(q))


def test_board_shows_target_price_and_costs_then_clears(board):
    root, add, screen = board
    for second in range(290, 300):
        index(root, second, 64000 + second, average="64100.5")
    index(root, 280, 1, delay=9)  # The clocks disagree, so this one is left out.
    put(root, quote())
    screen.publish(NOW)
    seen = json.loads((screen.out / "game.json").read_text())
    assert seen["market"]["target"] == 64000 and seen["market"]["ticker"] == T
    assert [p[1] for p in seen["points"]] == [64000 + s for s in range(290, 300)]
    assert seen["price"]["value"] == 64299 and seen["price"]["average"] == 64100.5
    assert seen["quote"]["yes"] == pytest.approx(96) and seen["quote"]["no"] == pytest.approx(5) and seen["recorder"]["ok"]
    index(root, 295.5, 64295.5)  # Saved late, a little behind the newest one.
    index(root, 300, 64400, delay=.1)
    put(root, {"gap": True})
    later = screen.look(NOW + timedelta(seconds=1))
    assert later["price"]["value"] == 64400 and 64295.5 in [p[1] for p in later["points"]] and later["quote"] == seen["quote"]  # Old, and its own time says so.
    add("KXBTC15M-26DEC190030-30", END)
    after = screen.look(END + timedelta(seconds=1))
    assert after["market"]["open"] == int(END.timestamp() * 1000) and not after["points"] and after["quote"] is None and after["price"] is None


def test_board_survives_a_missing_recorder(board, caplog):
    root, _, screen = board
    index(root, 299, 64000)
    assert screen.look(NOW)["recorder"]["ok"]
    path = root / "state/kalshi_lab.sqlite3"
    screen.close()
    path.rename(path.with_suffix(".gone"))
    for _ in range(3):
        lost = screen.look(NOW + timedelta(seconds=2))
    assert not lost["recorder"]["ok"] and lost["market"]["ticker"] == T and caplog.text.count("Trying again") == 1
    assert screen.look(END + timedelta(seconds=1))["market"] is None
    path.with_suffix(".gone").rename(path)
    assert screen.look(NOW + timedelta(seconds=3))["recorder"]["ok"]


# Comparison


def observe(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS rounds(ticker TEXT PRIMARY KEY, first_seen TEXT, samples INTEGER, gaps INTEGER, delayed INTEGER, "
                   "reconnects INTEGER, pause REAL, partial INTEGER)")
        db.executemany("INSERT OR REPLACE INTO rounds VALUES(?,?,?,?,0,0,?,?)", [(t, "", s, g, p, part) for t, s, g, p, part in rows])


def test_copy_never_locks_the_writer_and_never_returns_half_a_write(tmp_path):
    path = tmp_path / "observations.sqlite3"
    observe(path, [("g0", 0, 0, 0, 0)])
    stop, clashes, writes = threading.Event(), [], [0]

    def writer():
        with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as db:
            while not stop.is_set():
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE rounds SET samples=samples+1, gaps=gaps+1")
                    db.execute("COMMIT")
                    writes[0] += 1
                except sqlite3.OperationalError as error:
                    clashes.append(error)
                stop.wait(.004)
    thread = threading.Thread(target=writer)
    thread.start()
    good_reads = 0
    try:
        # Disks differ a lot in speed, so keep going until both sides have done real work.
        deadline = time.monotonic() + 60
        while (good_reads < 100 or writes[0] < 20) and not clashes and time.monotonic() < deadline:
            try:
                data = totals.checked_copy(path)
            except totals.Unreadable:
                continue
            with closing(sqlite3.connect(":memory:")) as db:
                db.deserialize(data)
                a, b = db.execute("SELECT samples,gaps FROM rounds").fetchone()
                assert a == b and db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            good_reads += 1
    finally:
        stop.set()
        thread.join()
    assert good_reads >= 100 and writes[0] >= 20 and not clashes


def test_a_write_under_way_is_not_read(tmp_path):
    path = tmp_path / "observations.sqlite3"
    observe(path, [("g0", 1, 0, 0, 0)])
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE rounds SET samples=9")
        with pytest.raises(totals.Unreadable):
            totals.checked_copy(path)
        db.execute("ROLLBACK")
    assert totals.clean_games(path) == {"g0"}


@pytest.fixture
def ledgers(recorder):
    root, add = recorder
    games = [(f"KXBTC15M-G-{i:02}", OPEN + timedelta(minutes=15 * i)) for i in range(20)]
    for ticker, opened in games:
        add(ticker, opened, "finalized", "yes")
    stores = {}
    for name in totals.LEDGERS:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        stores[name] = OperationalStore(root / (name + ".sqlite3"))
    for key, recipe in ALL.items():
        name = "quiet/practice" if key in ("original", "hold", "later", "later_hold", "hundred") else "trials/execution_v2" if key.startswith("exec_") else "trials/trials"
        stores[name].get_or_init_cohort_forward_start(recipe.experiment_id, recipe.digest, utc_iso(OPEN + timedelta(minutes=1)))

    def trade(key, i, net, state="closed", reason="settled"):
        name = "quiet/practice" if key == "original" else "trials/trials"
        with closing(sqlite3.connect(root / (name + ".sqlite3"))) as db, db:
            db.execute("INSERT INTO paper_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                f"{key}{i}", ALL[key].experiment_id, games[i][0], "yes", state, utc_iso(games[i][1]), utc_iso(games[i][1]), "10",
                str(10 + net), "0", "0", reason, "{}"))
    clean = [(t, 100, 0, 1.0, 0) for t, _ in games]
    observe(root / "quiet/observations.sqlite3", clean)
    observe(root / "trials/observations.sqlite3", clean)
    yield root, games, trade
    for store in stores.values():
        store.close()


def test_only_games_every_ranked_recipe_could_see(ledgers):
    root, games, trade = ledgers
    for i in (0, 2, 3, 4, 5, 6):
        trade("settle", i, 1)
        trade("original", i, 2)
    trade("goal_1", 6, 0, "open", None)  # Unknown for one recipe, so left out for all.
    trade("goal_2", 5, 0, "closed", "unobserved_entry")
    trade("goal_3", 7, 1)  # Settled in the end, but nobody saw what became of its sale.
    with closing(sqlite3.connect(root / "trials/trials.sqlite3")) as db, db:
        db.execute("INSERT INTO paper_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "sale", ALL["goal_3"].experiment_id, "goal_37", games[7][0], "yes", "sell", "10", "0", ".9", "cancelled_unobserved",
            utc_iso(games[7][1]), utc_iso(games[7][1]), utc_iso(games[7][1]), "loss_stop", "{}"))
    observe(root / "quiet/observations.sqlite3", [(games[4][0], 100, 1, 1.0, 0)])
    observe(root / "trials/observations.sqlite3", [(games[3][0], 100, 0, 5.0, 0)])
    result = totals.compare(root, OPEN + timedelta(minutes=15 * 20, seconds=5))
    first = next(x for x in result["lists"] if x["kind"] == "recipes" and x["money"] == 2000)["windows"]["all"]
    rows = {r["key"]: r for r in first["rows"]}
    # Game 0 opened before the accounts began. 3 and 4 had breaks. 5, 6 and 7 are unknown for someone. Only game 2 is left.
    assert rows["settle"]["trades"] == rows["original"]["trades"] == 1 and D(rows["original"]["net"]) == 2
    assert first["games"] == 19 and first["counted"] == 14 and rows["goal_3"]["trades"] == 0 and first["rows"][0]["key"] == "original"
    assert sorted((x["kind"], x["money"], len(x["windows"]["all"]["rows"])) for x in result["lists"]) == [
        ("recipes", 100, 5), ("recipes", 2000, 23), ("stress", 2000, 3), ("timing", 100, 4), ("timing", 2000, 3)]
    day = next(x for x in result["lists"] if x["kind"] == "recipes" and x["money"] == 100)["windows"]["day"]
    assert day["counted"] == 17 and all(r["trades"] == 0 for r in day["rows"])


def test_totals_run_once_a_game_and_retry_after_trouble(ledgers, tmp_path, monkeypatch):
    root, games, _ = ledgers
    clock = [OPEN + timedelta(hours=1)]
    monkeypatch.setattr("kalshi_btc_lab.recipe_tests.worker.utc_now", lambda: clock[0])
    calls = []
    real = totals.compare
    monkeypatch.setattr("kalshi_btc_lab.recipe_tests.worker.compare", lambda *a: calls.append(1) or real(*a))
    work = Totals(root, tmp_path)
    work()
    work()
    assert len(calls) == 1 and json.loads((tmp_path / "compare.json").read_text())["through"] == utc_iso(clock[0])
    clock[0] += timedelta(minutes=16)
    work.again = 0
    work()
    assert len(calls) == 1  # The accounts need a moment to write down the last game.
    clock[0] += timedelta(minutes=2)
    work()
    assert len(calls) == 2
