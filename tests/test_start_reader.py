"""A reader must get past SQLite's false alarm about a read-only database, and past nothing else. Every price is invented.

The readers may not write in the recorder's folder. To SQLite, a save that is only halfway done can then look like damage.
Here a second process holds the recorder's database open and stops halfway on request, so SQLite itself raises each error.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib import import_module
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from kalshi_btc_lab import lab_worker, quiet_trial_worker, quiet_worker, start_reader
from kalshi_btc_lab.discovery.source import screen
from kalshi_btc_lab.lab_plan import ALL, atomic, freeze
from kalshi_btc_lab.recipe_tests import compare as recipe_totals, plan as recipe_plan, worker as recipe_worker
from kalshi_btc_lab.recipe_tests.game import Board
from site_recorder import Bitcoin, Recorder

ROOT = Path(__file__).parents[1]
MANIFESTS = ["compose.yaml", "deploy/proxmox-vm/compose.public.yaml"]
WORKERS = dict(quiet=quiet_worker, comparisons=quiet_trial_worker, lab=lab_worker)  # An error that stays ends these.
READERS = {**WORKERS, "recipe-tests": recipe_worker}  # Recipe tests wait like Live, but the game no longer counts.
GAME = Bitcoin(datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
PLAN = dict(budget="100.00", size=5, cap="12.00", days=1, baseline="goal_3", challenger="settle", slots=[dict(key="settle", cash="25", size=3)])
TEST, RECIPE_TEST = "a" * 24, dict(cap=None, days=1, slots=[dict(key="settle", cash="25", size=3)])
FALSE_ALARMS = [("header", "SQLITE_READONLY_RECOVERY"), ("marks", "SQLITE_READONLY_CANTINIT")]

# The -shm file starts with two copies of a header, which must match. Then come the marks that tell readers where to begin.
# It stays open to the end, because closing it would also drop SQLite's own locks on it.
RECORDER = """
import mmap, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE TABLE invented(x)")
db.commit()
with open(sys.argv[1] + "-shm", "r+b") as file, mmap.mmap(file.fileno(), 136) as index:
    whole = index[:]
    for line in sys.stdin:
        state = line.strip()
        if state == "header":
            index[56] ^= 1
        elif state == "marks":
            index[104:120] = b"\\xff" * 16
        elif state == "no table":
            db.execute("DROP TABLE observed_markets")
            db.commit()
        else:
            index[:] = whole
        print("done", flush=True)
"""


class GameOver(Exception):
    """The game was played to its end."""


class Stage:
    """Plays one game to a reader. Four seconds pass each time the reader sleeps."""

    def __init__(self, root, recorder):
        self.root, self.recorder = root, recorder
        self.second, self.pauses, self.passes = 0, 0, True
        self.tape = root / f"raw/date={GAME.opened.date()}/market={GAME.ticker}/orderbook_ws.jsonl"
        self.tape.parent.mkdir(parents=True)
        self.lab, self.tests = root.parent / "lab", root.parent / "recipe-tests"
        for folder in (self.lab, self.tests):
            for name in ("report", "inbox"):
                (folder / name).mkdir(parents=True)
        asked = GAME.opened - timedelta(minutes=1)
        atomic(self.lab / "inbox/plan.json", freeze(PLAN, asked))
        atomic(self.tests / f"inbox/{TEST}.json", recipe_plan.freeze(recipe_plan.settings(RECIPE_TEST), TEST, asked))
        self.leave("whole")  # Answers as soon as the recorder has the database open.

    def leave(self, state):
        self.recorder.stdin.write(state + "\n")
        self.recorder.stdin.flush()
        assert self.recorder.stdout.readline() == "done\n"

    def now(self):
        return GAME.opened + timedelta(seconds=self.second)

    def sleep(self, _):
        self.go_on()
        self.second += 4
        if self.second > 912:
            raise GameOver
        if 0 < self.second < 900:
            with self.tape.open("a") as tape:
                tape.write(json.dumps(GAME.frame(self.second, self.second)) + "\n")
        if self.state and self.second >= self.at:
            self.leave(self.state)
            self.state = None

    def pause(self, _):
        self.pauses += 1
        assert self.pauses < 50, "The reader never stops asking"
        self.go_on()

    def go_on(self):
        if self.passes:
            self.leave("whole")

    def play(self, run, state=None, *, at=300, passes=True, second=-6):
        """At one second of the game the recorder stops halfway. It goes on as soon as the reader waits, or never."""
        self.state, self.at, self.passes, self.second, self.pauses = state, at, passes, second, 0
        if second < 0:
            self.tape.unlink(missing_ok=True)
        with pytest.raises(GameOver):
            run()

    def problems(self):
        """Why the app's own check would not count this game."""
        return screen(self.root, GAME.opened, 1)[0]["reasons"]

    def recipe_test(self):
        """What the recipe test wrote down about this game."""
        [games] = (self.tests / "report" / TEST).glob("games-*.json")
        return json.loads(games.read_text())[GAME.ticker]


@pytest.fixture
def stage(tmp_path, monkeypatch):
    root = tmp_path / "input"
    Recorder(root).market(GAME)
    (root / "trials").mkdir()
    connect = sqlite3.connect
    # The readers get the recorder's folder read-only. This makes SQLite treat its -shm file as if that were so here.
    monkeypatch.setattr(sqlite3, "connect", lambda to, *a, **k: connect(f"{to}&readonly_shm=1" if str(to).endswith("?mode=ro") else to, *a, **k))
    with subprocess.Popen([sys.executable, "-c", RECORDER, str(root / "state/kalshi_lab.sqlite3")],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as recorder:
        stage = Stage(root, recorder)
        for worker in READERS.values():
            monkeypatch.setattr(worker, "utc_now", stage.now)
            monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 1000 + stage.second, sleep=stage.sleep))
            monkeypatch.setattr(worker, "open_reader", worker.open_reader)  # So that the original comes back after the test.
        monkeypatch.setattr(time, "sleep", stage.pause)  # Only the start module still sleeps here.
        monkeypatch.setattr(quiet_worker, "INPUT", root)
        monkeypatch.setattr(quiet_worker, "OUTPUT", root / "quiet")
        monkeypatch.setattr(quiet_trial_worker, "INPUT", root)
        monkeypatch.setattr(quiet_trial_worker, "HOME", root / "trials")
        monkeypatch.setattr(lab_worker.run, "__defaults__", (stage.lab, root))
        monkeypatch.setattr(lab_worker, "publish_recent", lambda *_: None)  # Has its own thread and copes with every error.
        monkeypatch.setattr(recipe_worker.run, "__defaults__", (stage.tests, root))
        for thread in ("board_thread", "repeat"):  # So do these.
            monkeypatch.setattr(recipe_worker, thread, lambda *_: None)
        yield stage


def service(name, which):
    return (ROOT / name).read_text(encoding="utf-8").split(f"\n  {which}:\n", 1)[1].split("\n\n", 1)[0]


def start(which):
    """Start a reader the way Compose does. If Compose ever starts a worker directly again, the tests fail with the crash itself."""
    module, *args = json.loads(re.search(r"^    command: (.+)$", service("compose.yaml", which), re.M).group(1))[2:]
    program = import_module(module)
    program.main(args) if args else program.run()


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_leaves_the_game_whole(stage, caplog, state, name):
    for which in ("quiet", "comparisons"):
        stage.play(lambda: start(which), state)
        assert stage.pauses == 1
    assert stage.problems() == []
    assert caplog.text.count(f"({name}). Asking again.") == 2


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_leaves_the_game_whole_in_a_fair_test(stage, state, name):
    stage.play(lambda: start("lab"), state)
    [folder] = [d for d in (stage.lab / "report").iterdir() if d.is_dir()]
    games = [json.loads(p.read_text())[GAME.ticker] for p in folder.iterdir() if p.stem not in ("plan", "scores")]
    assert stage.pauses == 1
    assert len(games) == len(ALL) + len(PLAN["slots"]) and not any(g["gap"] for g in games)


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_leaves_the_game_whole_in_a_recipe_test(stage, state, name):
    """Live asks again too. A recipe test copies what Live does with the recorder's answer."""
    stage.play(lambda: start("recipe-tests"), state)
    game = stage.recipe_test()
    assert (stage.pauses, game["gap"], game["issue"]) == (1, False, None)


@pytest.mark.parametrize("state,name,pauses", [(*alarm, 4) for alarm in FALSE_ALARMS] + [("no table", "SQLITE_ERROR", 0)])
def test_a_lasting_problem_costs_a_recipe_test_the_game_as_before(stage, state, name, pauses):
    """The recipe test itself goes on. From this second to the end it looks at the recorder's data eight times."""
    stage.play(lambda: start("recipe-tests"), state, at=880, passes=False)
    assert (stage.pauses, stage.recipe_test()["issue"]) == (8 * pauses, "gap")


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_does_not_hide_the_price_to_beat_on_the_home_page(stage, caplog, state, name):
    """The current game has its own look at the recorder's database, once a second beside the recipe tests."""
    with closing(Board(stage.root, stage.tests)) as board:
        for second in range(3):  # The first look opens the database too.
            stage.second = second
            stage.leave(state)
            seen = board.look(stage.now())
            assert (seen["recorder"]["ok"], seen["market"]["target"], stage.pauses) == (True, GAME.target, second + 1)
        assert "unavailable" not in caplog.text
        stage.passes = False
        stage.leave(state)
        assert not board.look(stage.now())["recorder"]["ok"]  # An error that stays is still shown.
        stage.leave("whole")
        assert board.look(stage.now())["recorder"]["ok"]


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_does_not_hold_up_the_comparison(stage, monkeypatch, state, name):
    """Else its totals would come a minute later. It asks for the games first and for the first account's trades last."""
    monkeypatch.setattr(recipe_totals, "clean_games", lambda _: set())
    monkeypatch.setattr(recipe_totals, "_accounts", lambda _: stage.leave(state) or {})
    stage.leave(state)
    assert recipe_totals.compare(stage.root, stage.now())["original"]["trades"] == 0
    assert stage.pauses == 2


def test_without_the_start_module_the_reader_ends_and_the_game_is_lost(stage):
    with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database"):
        stage.play(quiet_worker.run, "header")
    stage.leave("whole")
    stage.play(quiet_worker.run, second=stage.second)  # Docker starts it again.
    stage.play(quiet_trial_worker.run)
    assert stage.problems() == ["quiet partial"]


@pytest.mark.parametrize("which", WORKERS)
@pytest.mark.parametrize("state,name,pauses", [(*alarm, 4) for alarm in FALSE_ALARMS] + [("no table", "SQLITE_ERROR", 0)])
def test_a_problem_that_stays_ends_the_reader(stage, which, state, name, pauses):
    with pytest.raises(sqlite3.OperationalError) as ended:
        stage.play(lambda: start(which), state, at=30, passes=False)
    assert (ended.value.sqlite_errorname, stage.pauses) == (name, pauses)


def test_a_real_attempt_to_write_is_not_asked_again(stage):
    """It has the same words as the false alarm, but it is a mistake in the program."""
    with closing(start_reader.retrying(quiet_worker.open_reader)(stage.root)) as db:
        with pytest.raises(sqlite3.OperationalError, match="attempt to write a readonly database") as refused:
            db.execute("DELETE FROM markets")
        assert (refused.value.sqlite_errorname, stage.pauses) == ("SQLITE_READONLY", 0)


def test_an_answer_that_has_begun_is_not_disturbed(stage):
    """So it is enough to ask again when a question starts."""
    with closing(start_reader.retrying(quiet_worker.open_reader)(stage.root)) as db:
        rows = db.execute("SELECT name FROM sqlite_master")
        stage.leave("header")
        assert len(rows.fetchall()) > 10 and stage.pauses == 0


def test_paying_out_an_open_trade_is_asked_again_too(stage):
    paid = []
    broker = SimpleNamespace(episode_meta={"one": {"state": "open"}}, episodes={"one": SimpleNamespace(ticker=GAME.ticker)})
    with closing(start_reader.retrying(quiet_worker.open_reader)(stage.root)) as db:
        stage.leave("header")
        quiet_worker.settle_open(db, [SimpleNamespace(broker=broker, settle=lambda row, now: paid.append(row["ticker"]))], GAME.close)
    assert (paid, stage.pauses) == ([GAME.ticker], 1)


@pytest.mark.parametrize("name", MANIFESTS)
def test_both_compose_files_start_the_readers_this_way_and_keep_the_recorders_folder_read_only(name):
    for which, worker in READERS.items():
        module = worker.__name__.removeprefix("kalshi_btc_lab.")
        assert f'    command: ["python", "-m", "kalshi_btc_lab.start_reader", "{module}"]\n' in service(name, which)
        assert "/state:/input/state:ro\n" in service(name, which)


@pytest.mark.parametrize("args", [[], ["maker_worker"], ["quiet_worker", "lab_worker"]])
def test_it_starts_one_reader_that_it_was_made_for(args):
    with pytest.raises(SystemExit, match="quiet_worker, quiet_trial_worker, lab_worker, recipe_tests.worker"):
        start_reader.main(args)
