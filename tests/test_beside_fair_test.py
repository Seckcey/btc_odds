"""A Fair test must come out exactly the same whether or not recipe tests are running beside it."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

import pytest

from kalshi_btc_lab import quiet_worker
from kalshi_btc_lab.lab_plan import PERIOD, atomic, freeze
from kalshi_btc_lab.lab_worker import Session
from kalshi_btc_lab.recipe_tests import plan as rules
from kalshi_btc_lab.recipe_tests.worker import Worker
from site_recorder import Bitcoin, Recorder

START = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
GAMES = 3
SLOTS = [dict(key=k, cash="25", size=3) for k in ("settle", "goal_3", "lower_settle", "lower_3")]


def play(base, monkeypatch, *, beside, stop_one=False):
    """Both real workers read the same growing price file, like they do on the server."""
    root, lab, home = base / "input", base / "lab", base / "recipe-tests"
    for folder in (lab / "report", lab / "inbox", home):
        folder.mkdir(parents=True)
    clock = [START - timedelta(seconds=30)]
    monkeypatch.setattr(quiet_worker, "utc_now", lambda: clock[0])
    recorder = Recorder(root)
    plan = freeze(dict(budget="100.00", size=5, cap="12.00", slots=SLOTS, days=1, baseline="goal_3", challenger="settle"), clock[0])
    plan.update(id="ab" * 12, start=rules.utc_iso(START), end=rules.utc_iso(START + GAMES * PERIOD))
    session, worker = Session(lab, plan, clock[0]), Worker(home, root, clock[0]) if beside else None
    ids = ["a1" * 12, "b2" * 12, "c3" * 12]
    if worker:
        atomic(worker.report / "status.json", worker.status(clock[0]))
        for key in ids:
            rules.request_start(worker.inbox, worker.report, key, dict(slots=SLOTS, cap="12", days=1), clock[0])
    with closing(quiet_worker.open_reader(root)) as markets:
        def step():
            session.step(markets, root, clock[0])
            if worker:
                worker.step(clock[0])
                worker.watch(clock[0])
        for number in range(GAMES):
            game = Bitcoin(START + number * PERIOD)
            recorder.market(game)
            folder = root / f"raw/date={game.opened.date()}/market={game.ticker}"
            folder.mkdir(parents=True)
            with (folder / "orderbook_ws.jsonl").open("a") as tape:
                for second in range(1, 900):
                    clock[0] = game.opened + timedelta(seconds=second)
                    tape.write(json.dumps(game.frame(second, second)) + "\n")
                    tape.flush()
                    if second == 1 or second % 20 == 0:
                        step()
                    session.drain(root)
                    if worker:
                        worker.drain()
                    if worker and stop_one and number == 0 and second == 600:
                        atomic(worker.report / "status.json", worker.status(clock[0]))
                        rules.request_stop(worker.inbox, worker.report, ids[1], clock[0])
            recorder.market(game, "finalized")
            for wait in (4, 25):
                clock[0] = game.close + timedelta(seconds=wait)
                step()
    saved = {p.name: json.loads(p.read_text()) for p in sorted(session.path.iterdir()) if p.suffix == ".json"}
    tests = {}
    if worker:
        for key in ids:
            tests[key] = [s.event(t) for s in worker.tests[key].slots for t in [Bitcoin(START + n * PERIOD).ticker for n in range(GAMES)]] if not worker.tests[key].finished else None
        worker.close()
    session.close()
    return saved, tests


@pytest.fixture(scope="module")
def alone(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        return play(tmp_path_factory.mktemp("alone"), patch, beside=False)[0]


def test_a_fair_test_is_identical_with_recipe_tests_running(alone, tmp_path, monkeypatch):
    beside, tests = play(tmp_path, monkeypatch, beside=True)
    assert beside.keys() == alone.keys() and beside == alone
    assert sum(e["state"] in ("closed", "miss") for name, rows in alone.items() if name.startswith("slot") for e in rows.values()) >= 2  # Something really traded.
    first, *others = tests.values()
    assert first and all(t == first for t in others)


def test_stopping_one_recipe_test_moves_nothing_else(alone, tmp_path, monkeypatch):
    beside, tests = play(tmp_path, monkeypatch, beside=True, stop_one=True)
    assert beside == alone
    first, stopped, third = tests.values()
    assert stopped is None and first == third
