"""The value recipes on a live game, driven moment by moment with a fake clock and invented prices."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json
import shutil
import sqlite3

import pytest

from kalshi_btc_lab import quiet_worker
from kalshi_btc_lab.favorites.ledger import RulesChanged
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.value import ledger as ledger_module, worker
from kalshi_btc_lab.value.forward import Forward, near_minute
from kalshi_btc_lab.value.ledger import Ledger
from kalshi_btc_lab.value.recipes import KEYS, MINUTES, RECIPES
from kalshi_btc_lab.value.report import Publisher, coverage, games
from kalshi_btc_lab.value.rules import RULES
from kalshi_btc_lab.value.watch import Watch
from test_favorites import World, at, frame, index, market

LIVE = dict(status="active", result=None, settlement_ts=None, floor_strike_text="100000")
# When the recorder writes a new book, in seconds after a minute began. The last two come right after the minute ends.
FRAMES = (15, 30, 45, 58, 60.1, 60.4)
CHEAP = dict(bids=[(".79", "500")], asks=[(".80", "500")])
DEAR = dict(bids=[(".98", "500")], asks=[(".99", "500")])


def climbing(second):
    """Bitcoin rises by $30 in the first four minutes of the first game and hardly moves before and after."""
    return 100000 + 2 * (second % 2) + 30 * min(max(second / 240, 0), 1)


class Live:
    """A recorder that keeps recording, and a worker that can stop and start."""

    def __init__(self, folder, monkeypatch, recorded, hours=5):
        self.folder, self.now, self.news = folder, at(0, -60), []
        self.world = World(folder / "input")
        self.ledger = self.forward = None
        monkeypatch.setattr(quiet_worker, "utc_now", lambda: self.now)
        shutil.copy(recorded, self.world.root / "state/kalshi_lab.sqlite3")
        self.world.sql("DELETE FROM brti_observations WHERE source_ts_ms<?", (1000 * int(at(0, -3600 * hours).timestamp()),))

    def start(self, boundary=at(0, 0)):
        self.stop()
        self.ledger = Ledger(self.folder / "wallets.db", boundary, self.now)
        self.publisher = Publisher(self.ledger, self.folder / "report")
        self.forward = Forward(self.world.root, self.ledger, clock=lambda: self.now, tell=self.tell,
                               gap_file=self.folder / "gap.json")

    def tell(self, **news):
        self.news.append((self.now, news))
        self.publisher.tell(**news)

    def stop(self):
        if self.ledger:
            self.forward.close()
            self.ledger.close()

    def open(self, i=0, **changes):
        row = market(i, **(LIVE | changes))
        self.world.save(row)
        return row

    def show(self, row, i, second, **book):
        """The recorder saves one book, and the worker looks a moment later."""
        self.world.write(i, row["ticker"], "orderbook_ws", [frame(row, i, second, **CHEAP | book)])
        self.look(i, second + .05)

    def look(self, i, second):
        self.now = at(i, second)
        self.forward.step()

    def play(self, row, i=0, minutes=MINUTES, **book):
        for minute in minutes:
            for second in FRAMES:
                self.show(row, i, 60 * (minute - 1) + second, **book)

    def minutes(self):
        return [(r["minute"], r["reason"]) for r in self.ledger.db.execute("SELECT * FROM minutes ORDER BY opened,minute")]

    def bought(self, key, state=("open", "settled")):
        return [e for e in self.ledger.entries() if e["recipe"] == key and e["state"] in state]


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    """The recorder's database with five hours of index prices."""
    root, rows = tmp_path_factory.mktemp("recorded") / "input", []
    World(root)
    for second in range(-5 * 3600, 1800):
        r = index(0, second, climbing(second))
        data = json.loads(r["ws_message"]["msg"]["data"])
        rows.append((data["time"], r["received_at_utc"], data["value"], json.dumps(r["ws_message"])))
    path = root / "state/kalshi_lab.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO brti_observations(index_id,channel,source_ts_ms,received_at_utc,value,raw_json) "
                       "VALUES('BRTI','cfbenchmarks_value',?,?,?,?)", rows)
    return path


@pytest.fixture
def live(tmp_path, monkeypatch, recorded):
    live = Live(tmp_path, monkeypatch, recorded)
    live.start()
    yield live
    live.stop()


def test_a_whole_game_from_the_first_minute_to_the_official_result(live):
    row = live.open()
    live.play(row)
    assert live.minutes() == [(m, None) for m in MINUTES] and live.forward.state == "Waiting for the next game"
    # The climb becomes worth 80 cents after two minutes. $30 buys 36 contracts even if each costs 81 cents.
    entry, = live.bought("yardstick")
    first = json.loads(entry["facts"])
    assert first["value"] and not any(json.loads(r["facts"])["value"] for r in live.ledger.db.execute(
        "SELECT facts FROM minutes WHERE minute<?", (entry["minute"],)))
    assert [entry[k] for k in ("side", "share", "budget", "limit_price", "quantity", "cost", "fees")] == [
        "yes", "0.015", "30.0000", "0.81", "36", "29.2032", "0.403200"]
    assert live.ledger.cash["yardstick"] == D("1970.7968") and live.ledger.worth("yardstick") == 2000
    # Three purchases, two minutes apart, each a share of cash and open positions together.
    thirds = live.bought("in_thirds")
    assert len(thirds) == 3 and {b["minute"] - a["minute"] for a, b in zip(thirds, thirds[1:])} == {2}
    assert {e["budget"] for e in thirds} == {"20.0000"}
    steps = live.bought("build_up")
    assert 1 < len(steps) <= 4 and sum(D(e["share"]) for e in steps) <= D(".035")
    # A provisional result pays nothing. The final one pays every purchase once.
    live.world.save(row | dict(status="determined", result="yes"))
    live.look(0, 960)
    assert live.ledger.open_tickers() == [row["ticker"]]
    live.world.save(market(0))
    live.look(0, 980)
    assert not live.ledger.open_tickers() and live.ledger.cash["yardstick"] == D("2006.7968")
    assert live.ledger.cash["in_thirds"] == 2000 + sum(D(e["payout"]) - D(e["cost"]) for e in live.bought("in_thirds"))
    assert live.ledger.held == dict.fromkeys(KEYS, 0)


def test_a_loss_costs_the_stake_and_the_next_stake_is_smaller(live):
    live.play(live.open())
    live.world.save(market(0, result="no"))
    live.look(0, 980)
    entry, = live.bought("yardstick")
    assert D(entry["payout"]) == 0 and live.ledger.cash["yardstick"] == D("1970.7968")


def test_every_decision_is_told_before_its_order_arrives(live):
    row = live.open()
    live.play(row, minutes=range(1, 5))
    assert [(round((when - at(0, 0)).total_seconds(), 2), n["minute"]) for when, n in live.news] == [
        (60.15, 1), (120.15, 2), (180.15, 3), (240.15, 4)]
    told = json.loads((live.folder / "report/now.json").read_text())
    assert (told["ticker"], told["minute"], told["rules"], told["reason"]) == (row["ticker"], 4, RULES, None)
    assert told["at"] == utc_iso(at(0, 240)) and told["told"] == utc_iso(at(0, 240.15)) and told["limit"] == "0.81"
    # It says what each recipe wants in total. What was bought before is the business of whoever acts on it.
    assert told["wants"]["yardstick"] == "0.015" and told["facts"]["side"] == "yes" and set(told["wants"]) <= set(KEYS)


def test_without_a_price_at_the_minute_the_reason_is_told(live):
    row = live.open()
    live.play(row, minutes=[1], bids=[])
    told = json.loads((live.folder / "report/now.json").read_text())
    assert (told["reason"], told["facts"], told["limit"], told["wants"]) == ("no_prices", None, None, {})
    assert live.minutes() == [(1, "no_prices")]


def test_a_restart_between_two_minutes_changes_nothing(tmp_path, monkeypatch, recorded):
    found = []
    for name, stop in (("one", None), ("two", 5)):
        (tmp_path / name).mkdir()
        live = Live(tmp_path / name, monkeypatch, recorded)
        live.start()
        row = live.open()
        for minute in MINUTES:
            live.play(row, minutes=[minute])
            if minute == stop:
                live.start()
        found.append(([dict(e) for e in live.ledger.entries()], live.minutes()))
        live.stop()
    assert found[0] == found[1] and found[0][0]


def test_a_minute_missed_during_a_restart_is_judged_but_never_bought(live):
    row = live.open()
    live.play(row, minutes=range(1, 4))
    before = len(live.ledger.entries())
    # The recorder goes on alone for a minute and a half.
    live.stop()
    live.world.write(0, row["ticker"], "orderbook_ws", [frame(row, 0, 180 + s, **CHEAP) for s in (*FRAMES, 70)])
    # The price to beat that the first minutes were judged by goes on, as it would without a restart.
    live.world.save(row | dict(floor_strike_text="100009"))
    live.now = at(0, 270)
    live.start()
    live.look(0, 270)
    assert live.minutes()[-1] == (4, "late") and len(live.news) == 3
    missed = live.ledger.entries()[before:]
    assert missed and {(e["state"], e["reason"], e["minute"]) for e in missed} == {("missed", "late", 4)}
    # What was seen of the missed minute still counts for the ones after it.
    live.play(row, minutes=[5, 6])
    assert live.minutes()[-2:] == [(5, None), (6, None)]
    six = json.loads(live.ledger.db.execute("SELECT facts FROM minutes WHERE minute=6").fetchone()[0])
    assert {"held", "paused"} <= set(six["reasons"]) and six["strike"] == 100000


def test_nothing_is_told_before_it_is_saved(live, monkeypatch):
    row, saved, publish = live.open(), [], live.publisher.tell

    def tell(**news):
        with closing(sqlite3.connect(live.folder / "wallets.db")) as db:
            saved.append(db.execute("SELECT facts,finished FROM minutes WHERE minute=?", (news["minute"],)).fetchone())
        publish(**news)
    live.publisher.tell = tell
    live.play(row, minutes=range(1, 5))
    assert [facts for facts, _ in saved] == [n["facts"].text() for _, n in live.news] and len(saved) == 4
    # A minute with orders is finished only when they are through.
    assert saved[0][1] and not saved[3][1] and not live.ledger.unfinished()
    record, trouble = live.ledger.record, [sqlite3.OperationalError("database or disk is full")]

    def full(*args, **more):
        if trouble:
            raise trouble.pop()
        record(*args, **more)
    monkeypatch.setattr(live.ledger, "record", full)
    with pytest.raises(sqlite3.OperationalError):
        live.play(row, minutes=[5])
    assert len(live.news) == 4 and live.minutes()[-1][0] == 4
    live.show(row, 0, 300.4)
    assert len(live.news) == 5 and live.minutes()[-1] == (5, None)


class Crash(BaseException):
    """The power is gone."""


@pytest.mark.parametrize("back", [250, 1000], ids=["in the same game", "in the next game"])
def test_what_was_told_right_before_a_crash_stays_as_it_was(live, back):
    row, publish = live.open(), live.publisher.tell
    live.play(row, minutes=range(1, 4))
    before = len(live.ledger.entries())

    def last_words(**news):
        publish(**news)
        raise Crash
    live.publisher.tell = last_words
    with pytest.raises(Crash):
        live.play(row, minutes=[4])
    told = json.loads((live.folder / "report/now.json").read_text())
    assert told["minute"] == 4 and told["wants"] and len(live.ledger.entries()) == before
    # After the restart, the worker would judge that minute in another way. It must not even try.
    live.world.sql("DELETE FROM brti_observations")
    live.world.write(0, row["ticker"], "orderbook_ws", [frame(row, 0, 240.4, **CHEAP)])
    live.now = at(0, back)
    live.start()
    kept = live.ledger.db.execute("SELECT * FROM minutes WHERE minute=4").fetchone()
    assert (kept["reason"], json.loads(kept["facts"]), kept["recorded"], kept["finished"]) == (
        None, told["facts"], told["told"], utc_iso(live.now))
    # Nobody knows what its orders would have bought. The recipes that already had all they want sent none.
    lost = live.ledger.entries()[before:]
    assert lost and {(e["state"], e["reason"], e["minute"]) for e in lost} == {("missed", "late", 4)}
    assert {e["recipe"]: e["share"] for e in lost if e["recipe"] != "build_up"}.items() <= told["wants"].items()
    live.look(0, back)
    assert live.minutes()[3] == (4, None) and len([m for m, _ in live.minutes() if m == 4]) == 1 and len(live.news) == 4
    assert not live.ledger.unfinished()


@pytest.mark.parametrize("failures", [3, 10**6], ids=["works again", "stays broken"])
def test_a_note_that_cannot_be_written_is_tried_again_while_it_counts(tmp_path, monkeypatch, recorded, caplog, failures):
    bought = []
    for name in ("fine", "broken"):
        (tmp_path / name).mkdir()
        live = Live(tmp_path / name, monkeypatch, recorded)
        live.start()
        row, publish, tries = live.open(), live.publisher.tell, []
        live.play(row, minutes=range(1, 4))

        def tell(**news):
            tries.append(news)
            if name == "broken" and len(tries) <= failures:
                raise OSError("No space left on device")
            publish(**news)
        live.publisher.tell = tell
        live.play(row, minutes=[4])
        for second in range(241, 250):
            live.look(0, second)
        told = json.loads((live.folder / "report/now.json").read_text())
        bought.append([dict(e) for e in live.ledger.entries()])
        live.stop()
    # Paper goes on in the same way. The note is the same one every time, so nobody can take it for a new decision.
    assert bought[0] == bought[1] and all(news is tries[0] or news == tries[0] for news in tries)
    errors = [r.message for r in caplog.records]
    if failures == 3:
        assert len(tries) == 4 and (told["minute"], told["told"]) == (4, utc_iso(at(0, 240.15))) and not errors
    else:
        assert told["minute"] == 3 and errors == [f"Nobody could be told what was decided for minute 4 of {row['ticker']}"]
        assert max(when for when, _ in live.news) <= at(0, 245.1)


def test_a_worker_that_starts_in_the_middle_waits_for_the_next_game(live):
    row = live.open()
    live.stop()
    (live.folder / "wallets.db").unlink()
    live.now = at(0, 100)
    live.start(boundary=at(1, 0))
    assert live.forward.state == "Waiting for the first full game"
    live.play(row, minutes=range(3, 14))
    assert not live.minutes() and coverage(live.ledger)["games"] == coverage(live.ledger)["missing"] == 0
    live.play(live.open(1), 1, minutes=[1])
    assert live.minutes() == [(1, None)]


@pytest.mark.parametrize("missing", ["floor_strike_text", "strike_type"])
def test_a_price_to_beat_that_comes_late_is_not_used_for_the_minute_before(live, missing):
    """Neither the price nor what it means may come from after the minute."""
    row = live.open()
    live.world.save(row | {missing: None})
    for second in FRAMES[:-2]:
        live.show(row, 0, second)
    live.world.save(row)
    live.look(0, 60.05)
    for second in FRAMES[-2:]:
        live.show(row, 0, second)
    live.play(row, minutes=[2])
    assert live.minutes() == [(1, "strike"), (2, None)]


def test_a_price_to_beat_found_after_a_restart_says_nothing_about_the_minutes_before(live):
    """Nobody can tell when it came. So those minutes give no later one a reason to buy."""
    row = live.open(floor_strike_text=None)
    live.stop()
    live.world.write(0, row["ticker"], "orderbook_ws", [frame(row, 0, 60 * m + s, **CHEAP) for m in range(3) for s in FRAMES] + [frame(row, 0, 190, **CHEAP)])
    live.world.save(row | dict(floor_strike_text="100000"))
    live.now = at(0, 200)
    live.start()
    live.look(0, 200)
    assert live.minutes() == [(1, "late"), (2, "late"), (3, "late")] and not live.news
    live.play(row, minutes=range(4, 7))
    facts = [r["facts"] and json.loads(r["facts"]) for r in live.ledger.db.execute("SELECT facts FROM minutes ORDER BY minute")]
    assert facts[:3] == [None] * 3 and all(f["value"] for f in facts[3:])
    assert [("held" in f["reasons"], f["again"]) for f in facts[3:]] == [(False, False), (False, False), (True, True)]


def test_other_kinds_of_games_are_left_alone(live):
    live.play(live.open(strike_type="less"), minutes=[1])
    assert live.minutes() == [(1, "strike_type")]


def test_an_index_that_stops_ends_in_no_decision(tmp_path, monkeypatch, recorded):
    live = Live(tmp_path, monkeypatch, recorded, hours=1)
    live.start()
    row = live.open()
    live.play(row, minutes=[1])
    # An hour of prices is not enough for a forecast that looks back four hours.
    assert live.minutes() == [(1, "index_history")]
    live.world.sql("DELETE FROM brti_observations WHERE source_ts_ms>?", (1000 * int(at(0, 110).timestamp()),))
    live.play(row, minutes=[2])
    assert len(live.minutes()) == 1
    # The minute is over for good after a second and a half without a price.
    live.look(0, 121.6)
    assert live.minutes()[-1] == (2, "brti")
    live.stop()


def test_a_quiet_book_counts_only_after_the_next_update(live):
    row = live.open()
    live.play(row, minutes=range(1, 5))
    count = len(live.ledger.entries())
    live.show(row, 0, 290)
    for second in (300.5, 302, 303):
        live.look(0, second)
    assert live.minutes()[-1][0] == 4
    # This update shows that nothing was lost. Its own, much worse price plays no part.
    live.show(row, 0, 303.5, **DEAR)
    assert live.minutes()[-1] == (5, None) and len(live.ledger.entries()) > count
    assert {e["limit_price"] for e in live.ledger.entries()[count:]} == {"0.81"}


def test_a_silent_recorder_means_no_trade(live):
    row = live.open()
    live.play(row, minutes=range(1, 5))
    live.show(row, 0, 290)
    for second in (300.5, 303, 304.9):
        live.look(0, second)
    assert live.minutes()[-1][0] == 4
    live.look(0, 306.6)
    assert live.minutes()[-1] == (5, "book_unconfirmed")
    live.show(row, 0, 330)
    live.play(row, minutes=[7])
    assert dict(live.minutes())[7] is None


def test_no_recording_at_all(live):
    live.open()
    for second in (0, 61, 66.6, 121, 127):
        live.look(0, second)
    assert live.minutes() == [(1, "book_missing"), (2, "book_missing")]


@pytest.mark.parametrize("trouble,reason", [
    (dict(session_id="second"), "book_gap"), (dict(sid_seq_rejected=True), "book_gap"), (dict(fee="2"), "fee_changed"),
    (dict(eval_fee_confirmed=False), "fee_unconfirmed"),
])
def test_trouble_while_the_order_travels_cancels_it(live, trouble, reason):
    row = live.open()
    live.play(row, minutes=range(1, 4))
    count = len(live.ledger.entries())
    for second in FRAMES[:-1]:
        live.show(row, 0, 180 + second)
    live.show(row, 0, 240.2, **trouble)
    live.show(row, 0, 240.4)
    live.show(row, 0, 240.6)
    entries = live.ledger.entries()[count:]
    assert entries and {(e["state"], e["reason"], e["minute"]) for e in entries} == {("missed", reason, 4)}
    # The try cost nothing, so the recipe may buy at the next minute.
    live.play(row, minutes=[5])
    assert live.bought("yardstick")


def test_the_book_at_arrival_decides_the_fill(live):
    row = live.open()
    live.play(row, minutes=range(1, 4), bids=[(".70", "500")], asks=[(".75", "500")])
    assert not live.bought("yardstick", ("open", "missed"))
    for second in FRAMES[:-1]:
        live.show(row, 0, 180 + second)
    # Two contracts for 81 cents, and the rest costs more than the order may pay.
    live.show(row, 0, 240.2, asks=[(".81", "2"), (".82", "500")])
    live.show(row, 0, 240.4)
    entry, = live.bought("yardstick")
    assert (entry["requested"], D(entry["quantity"]), json.loads(entry["fills"])[0]["price"]) == ("36", 2, "0.81")
    for second in FRAMES[:-1]:
        live.show(row, 0, 240 + second)
    live.show(row, 0, 300.2, asks=[(".82", "500")])
    live.show(row, 0, 300.4)
    assert {e["reason"] for e in live.bought("in_thirds", ("missed",))} <= {"no_fill"}


def test_an_empty_wallet_waits(live):
    live.ledger.cash["yardstick"] = D(".50")
    live.play(live.open(), minutes=range(1, 6))
    assert {e["reason"] for e in live.bought("yardstick", ("missed",))} == {"budget_too_small"}


def test_the_moments_around_a_minute_end_stay_free():
    assert [near_minute(at(0, s)) for s in (56, 57, 60, 66, 68)] == [False, True, True, True, False]


# The book watcher on its own

def watched(*rows):
    row = market(**LIVE)
    watch = Watch(row)
    for seq, (second, changes) in enumerate(rows, 1):
        r = frame(row, 0, second, **dict(seq=seq) | changes)
        watch.consume(r, parse_utc(r["received_at_utc"]))
    return watch


def bid(up):
    up = D(up)
    return dict(bids=[(str(up), "5")], asks=[(str(up + D(".01")), "5")])


def test_the_lowest_bid_of_a_stretch_of_time():
    watch = watched((1, bid(".80")), (100, bid(".70")), (110, bid(".85")), (200, bid(".84")))

    def low(side, start, end):
        return watch.lowest(side, at(0, start), at(0, end))
    # The bid that already stood at the start counts too.
    assert low("yes", 90, 150) == D(".70") and low("yes", 105, 150) == D(".70") and low("yes", 110, 150) == D(".85")
    assert low("yes", 150, 250) == D(".84") and low("no", 90, 250) == D(".14")
    # Before the first book nothing is known, and a stretch cannot start before the game.
    assert low("yes", -100, .5) is None and low("yes", -100, 50) == D(".80")


def test_a_break_hides_what_happened_during_it():
    second = dict(session_id="second")
    watch = watched((1, bid(".80")), (100, bid(".80")), (104, bid(".80") | second), (200, bid(".80") | second | dict(seq=4)),
                    (206, bid(".80") | dict(session_id="third")), (240, bid(".80") | dict(session_id="third", seq=6)))

    def low(start, end):
        return watch.lowest("yes", at(0, start), at(0, end))
    # Four seconds without a book are accepted, six are not.
    assert low(90, 150) == D(".80") and low(150, 199) == D(".80") and low(150, 230) is None and low(206, 230) == D(".80")


def test_a_quiet_market_is_not_a_break():
    assert watched((1, bid(".80")), (100, bid(".81"))).lowest("yes", at(0, 10), at(0, 90)) == D(".80")


# The wallet file on its own

@pytest.fixture
def ledger(tmp_path):
    with closing(Ledger(tmp_path / "w.db", at(0, 0), at(0, 0))) as ledger:
        yield ledger


def purchase(key="yardstick", cost="10", **changes):
    return dict(recipe=key, state="open", side="yes", share="0.015", budget="30", requested="12", quantity="12", cost=cost,
                fees="0.1") | changes


def test_saved_evidence_is_final(ledger):
    ledger.record("T", at(0, 0), 1, at(0, 61), reason="late", entries=[purchase()])
    for sql in ("UPDATE meta SET value='x'", "DELETE FROM meta", "UPDATE minutes SET reason='x'", "DELETE FROM minutes", "UPDATE minutes SET finished='x'",
                "UPDATE entries SET cost='1'", "DELETE FROM entries", "UPDATE entries SET state='settled'"):
        with pytest.raises(sqlite3.DatabaseError):
            with ledger.db:
                ledger.db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        ledger.record("T", at(0, 0), 1, at(0, 62), reason="late")
    with pytest.raises(ValueError, match="before it closes"):
        ledger.settle("T", "yes", at(0, 899))
    ledger.settle("T", "yes", at(0, 900))
    ledger.settle("T", "yes", at(0, 901))
    assert ledger.cash["yardstick"] == 2002


def test_orders_are_added_to_a_decision_once(ledger):
    ledger.record("T", at(0, 0), 1, at(0, 61), reason="x", entries=None)
    for sql in ("UPDATE minutes SET finished=NULL", "UPDATE minutes SET reason='y'", "UPDATE minutes SET reason='y',finished='z'"):
        with pytest.raises(sqlite3.DatabaseError):
            with ledger.db:
                ledger.db.execute(sql)
    assert ledger.last_minute("T") == 1 and not ledger.version
    ledger.finish("T", 1, at(0, 62), [purchase()])
    for entries in ([], [purchase("in_thirds")]):
        with pytest.raises(sqlite3.DatabaseError):
            ledger.finish("T", 1, at(0, 63), entries)
    assert len(ledger.entries()) == ledger.version == 1 and (ledger.cash["yardstick"], ledger.cash["in_thirds"]) == (1990, 2000)


def test_a_wallet_cannot_borrow_and_a_failed_save_changes_nothing(ledger):
    with pytest.raises(ArithmeticError):
        ledger.record("T", at(0, 0), 1, at(0, 61), reason="late", entries=[purchase(cost="2000.01")])
    with pytest.raises(sqlite3.IntegrityError):
        ledger.record("T", at(0, 0), 1, at(0, 61), reason="late", entries=[purchase(), purchase()])
    assert ledger.cash["yardstick"] == 2000 and not ledger.entries() and ledger.last_minute("T") == 0 and not ledger.games


def test_wallets_come_back_after_a_restart(tmp_path, ledger):
    ledger.record("A", at(0, 0), 1, at(0, 61), reason="late", entries=[purchase(), purchase("in_thirds")])
    ledger.record("A", at(0, 0), 2, at(0, 121), reason="late", entries=[purchase("in_thirds", "20")])
    ledger.record("B", at(1, 0), 1, at(1, 61), reason="late", entries=[purchase("in_thirds", "5")])
    ledger.settle("A", "yes", at(0, 905))
    with closing(Ledger(tmp_path / "w.db", at(9, 0), at(9, 0))) as again:
        assert (again.cash, again.held, again.games, again.minutes, again.latest) == (
            ledger.cash, ledger.held, ledger.games, ledger.minutes, ledger.latest)
        assert again.boundary == at(0, 0) and again.created == ledger.created
        assert again.cash["in_thirds"] == 2000 - 35 + 24 and again.worth("in_thirds") == 2000 - 30 + 24
        assert [(b.minute, b.share) for b in again.bought("in_thirds", "A")] == [(1, D(".015")), (2, D(".015"))]


def test_only_the_same_rules_may_go_on(tmp_path, monkeypatch):
    path = tmp_path / "w.db"
    monkeypatch.setattr(ledger_module, "RULES", "old")
    Ledger(path, at(0, 0), at(0, 0)).close()
    monkeypatch.setattr(ledger_module, "RULES", "new")
    with pytest.raises(RulesChanged):
        Ledger(path, at(0, 0), at(0, 0))
    # A code from before an update that changed nothing for the recipes that stay.
    monkeypatch.setattr(ledger_module, "EARLIER", ("old",))
    with closing(Ledger(path, at(0, 0), at(0, 0))) as ledger:
        ledger.record("T", at(0, 0), 1, at(0, 61), reason="late", entries=[purchase()])


def test_a_recipe_that_no_longer_exists_leaves_the_others_alone(tmp_path):
    path = tmp_path / "w.db"
    with closing(Ledger(path, at(0, 0), at(0, 0))) as ledger:
        with ledger.db:
            ledger.db.execute("INSERT INTO minutes VALUES('T',1,?,'late',NULL,?,?)", (utc_iso(at(0, 0)), *[utc_iso(at(0, 61))] * 2))
            ledger.db.execute("INSERT INTO entries(recipe,ticker,minute,state,side,share,quantity,cost,fees) "
                              "VALUES('gone','T',1,'open','yes','.01','5','4','0')")
    with closing(Ledger(path, at(0, 0), at(0, 0))) as ledger:
        ledger.settle("T", "yes", at(0, 905))
        assert set(ledger.cash.values()) == {D(2000)} and not ledger.open_tickers()
        Publisher(ledger, tmp_path / "report").publish("x", at(1, 0))


# What the pages get

def test_all_purchases_of_a_game_count_as_one_trade(live):
    row = live.open()
    live.play(row)
    live.world.save(market(0))
    live.look(0, 980)
    live.publisher.publish(live.forward.state, live.now)
    board = json.loads((live.folder / "report/results.json").read_text())
    assert (board["rules"], board["boundary"], board["at"]) == (RULES, utc_iso(at(0, 0)), utc_iso(live.now))
    assert [r["key"] for r in board["recipes"]] == [r.key for r in RECIPES]
    thirds = next(r for r in board["recipes"] if r["key"] == "in_thirds")
    bought = live.bought("in_thirds")
    assert (thirds["entered"], thirds["settled"], thirds["wins"], thirds["start"]) == (1, 1, 1, "2000.0000")
    assert D(thirds["net"]) == sum(D(e["payout"]) - D(e["cost"]) for e in bought)
    assert D(thirds["balance"]) == live.ledger.cash["in_thirds"]
    detail = json.loads((live.folder / "report/recipes/in_thirds.json").read_text())
    game, = detail["rows"]
    assert (game["ticker"], game["closed"], len(game["buys"]), D(game["quantity"])) == (
        row["ticker"], utc_iso(at(0, 900)), 3, sum(D(e["quantity"]) for e in bought))
    assert D(game["net"]) == D(thirds["net"]) and detail["curve"][-1][1] == thirds["balance"]
    assert game["buys"][0]["facts"]["reasons"] and game["buys"][0]["fills"][0]["price"] == "0.80"
    assert board["coverage"] == dict(games=1, missing=0, minutes=13, per_game=13, skipped={})


def test_a_game_without_any_purchase_shows_why():
    tries = [purchase(ticker="T", opened="o", minute=m, state="missed", reason=r, cost=None) for m, r in ((1, "late"), (2, "no_fill"))]
    found, = games(tries)
    assert (found["state"], found["reason"], found["buys"]) == ("missed", "no_fill", [])
    found, = games(tries + [purchase(ticker="T", opened="o", minute=3)])
    assert (found["state"], found["reason"], found["cost"], len(found["buys"])) == ("open", None, "10", 1)


def test_games_and_minutes_that_were_not_seen_are_counted(ledger):
    ledger.record("A", at(0, 0), 1, at(0, 61), reason="late")
    ledger.record("D", at(3, 0), 1, at(3, 61), reason="book_gap")
    ledger.record("D", at(3, 0), 2, at(3, 121), reason="book_gap")
    assert coverage(ledger) == dict(games=2, missing=2, minutes=3, per_game=13, skipped=dict(book_gap=2, late=1))


def test_reports_are_written_again_only_after_something_was_bought(live):
    live.publisher.publish("x", at(0, 0))
    path = live.folder / "report/recipes/yardstick.json"
    path.write_text("untouched")
    live.publisher.publish("x", at(0, 5))
    assert path.read_text() == "untouched"
    live.play(live.open(), minutes=range(1, 6))
    live.publisher.publish("x", live.now)
    assert json.loads(path.read_text())["rows"][0]["state"] == "open"


def test_the_worker_starts_with_the_next_full_game_and_publishes_at_once(tmp_path, monkeypatch):
    World(tmp_path / "input")
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(worker, "utc_now", lambda: at(0, 100))
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            raise SystemExit
    monkeypatch.setattr(worker.time, "sleep", nap)
    monkeypatch.setattr(worker.signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit):
        worker.run(tmp_path / "home", tmp_path / "input")
    report = json.loads((tmp_path / "home/report/results.json").read_text())
    assert parse_utc(report["boundary"]) == at(1, 0) and naps == [.5, .5]
    assert len(report["recipes"]) == 17 and {r["balance"] for r in report["recipes"]} == {"2000.0000"}
    assert timedelta(0) == parse_utc(report["at"]) - at(0, 100)
