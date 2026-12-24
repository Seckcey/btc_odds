"""The whole Paper app on made-up prices, for trying it out and for browser checks. Loopback, no network, no real account.

The recorder is a stand-in. Recipe tests and the website are the real programs, so a test started here really plays.
Run with an empty folder to work in: python tests/site_demo.py FOLDER [PORT]
"""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import logging
import multiprocessing
import os
from pathlib import Path
from random import Random
import secrets
import sys
import threading
import time

from kalshi_btc_lab.auth import hash_password
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.lab_plan import PERIOD, atomic, boundary, read
from kalshi_btc_lab.recipe_tests import compare, plan as rules, worker as recipe_worker
from kalshi_btc_lab.recipe_tests.engine import Game
from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now

from site_recorder import Bitcoin, Recorder
import site_samples

USER, PASSWORD = "tester", "sample-only-password"
# Three tests with a past. IDs are fixed so checks can find them.
DONE, SOLO, PAIR = "d0" * 12, "50" * 12, "2a" * 12
SETUPS = {
    DONE: (74, dict(slots=[dict(key="lower_settle", cash="100", size=5)], cap="6", days=1)),
    SOLO: (22, dict(slots=[dict(key="settle", cash="100", size=5)], cap="6", days=7)),
    PAIR: (14, dict(slots=[dict(key="goal_3", cash="60", size=5), dict(key="lower_7", cash="40", size=4)], cap="9", days=7)),
}


def past(data, now, setups=SETUPS):
    """Play earlier games through the real worker, quickly."""
    recorder, home = Recorder(data), data / "recipe-tests"
    home.mkdir(exist_ok=True)
    first = boundary(now) - max(n for n, _ in setups.values()) * PERIOD
    with closing(recipe_worker.Worker(home, data, first - PERIOD)) as worker:
        opened = first
        while opened < boundary(now):
            before = opened - timedelta(seconds=30)
            atomic(worker.report / "status.json", worker.status(before))
            for key, (games, asked) in setups.items():
                if opened == boundary(now) - games * PERIOD:
                    rules.request_start(worker.inbox, worker.report, key, asked, before)
            number = (opened - first) // PERIOD
            game = Bitcoin(opened)
            recorder.market(game)
            worker.step(opened + timedelta(seconds=1))
            seconds = [*range(2, 170, 4), *range(170, 900)]
            if number % 19 == 7:
                seconds = [s for s in seconds if not 400 < s < 412]  # A break in the prices.
            for seq, second in enumerate(seconds if worker.game else [], 1):
                worker.game.consume(game.frame(second, seq), opened + timedelta(seconds=second))
                if second % 5 == 0:
                    worker.watch(opened + timedelta(seconds=second))
            recorder.market(game, "finalized")
            worker.step(game.close + timedelta(seconds=4))
            worker.step(game.close + timedelta(seconds=25))
            stopped = DONE in worker.tests and not worker.tests[DONE].finished and number == 45
            if stopped:
                atomic(worker.report / "status.json", worker.status(game.close + timedelta(seconds=30)))
                rules.request_stop(worker.inbox, worker.report, DONE, game.close + timedelta(seconds=30))
            opened += PERIOD
        worker.step(now)
        atomic(worker.report / "status.json", worker.status(now))
    return recorder


def totals(now):
    """Invented comparison totals in the shape the real worker publishes."""
    lists = []
    for (kind, money), keys in compare.groups().items():
        windows = {}
        for name, games, counted in (("day", 96, 41), ("week", 672, 388), ("all", 1310, 702)):
            rows = []
            for key in keys:
                dice = Random(f"{key}{name}{money}")
                trades = dice.randint(6, 30) * max(1, counted // 60)
                nets = [D(dice.choice([4, 5, 5, 6, 3, -11, -38])) * (1 if money == 2000 else D(".06")) for _ in range(trades)]
                rows.append(dict(key=key, net=str(sum(nets)), trades=trades, wins=sum(n > 0 for n in nets), worst=str(min(nets))))
            rows.sort(key=lambda r: -D(r["net"]))
            windows[name] = dict(start=utc_iso(now - games * PERIOD), games=games, counted=counted, missing=games - counted, rows=rows)
        lists.append(dict(kind=kind, money=money, windows=windows))
    recent = [dict(ticker=Bitcoin(boundary(now) - i * 9 * PERIOD).ticker, side="yes" if i % 2 else "no", at=utc_iso(now - i * 9 * PERIOD), end=utc_iso(boundary(now) - i * 9 * PERIOD),
                   cost="93.4100", received="100.0000" if i % 5 else "0.0000", fees=".41", net="6.5900" if i % 5 else "-93.4100", reason="market_settlement") for i in range(3, 15)]
    return dict(at=utc_iso(now), through=utc_iso(boundary(now)), bar=dict(day=10, week=50, all=50), lists=lists,
                original=dict(net="-41.2200", trades=212, wins=188, last=recent[0]["at"], recent=recent))


def briefing(now):
    arm = lambda net, trades: dict(observed=402, net=net, trades=trades, fees="2.1100", drawdown="3.9000", equity="104", actions=[])
    arms = {"100": arm("4.1200", 121), "benchmark": arm("2.9600", 164), "stress": arm("-.8400", 97)}
    old = dict(id=1, start=utc_iso(now - timedelta(days=21)), plan=dict(slots=[["timer_3", 5], ["goal_3", 5]], cap=7, allocation=100), verdict="Rejected · no demonstrated advantage",
               clean=1251, rounds=1344, target=1344, delta="-6.1000", excluded={}, arms=dict(arms, **{"100": arm("-3.8000", 610)}))
    return dict(
        at=utc_iso(now), computed_at=utc_iso(now - timedelta(minutes=4)), period=utc_iso(boundary(now)), state="Waiting for the next game",
        quality=dict(awaiting_readers=False, count=96, clean=82, shared=9, delayed=4, reasons={"quiet pause ≥5s": 9}),
        research=dict(id=2, version="a" * 12, start=utc_iso(now - timedelta(days=8)), frozen=utc_iso(now - timedelta(days=5)), forward=utc_iso(now - timedelta(days=5)),
                      phase="forward", count=431, target=1344, backlog=0, day=[96, 88], daily_net="0.3", trials=2100, families=25, folds=[], baseline=[],
                      usable=590, processed=623, excluded={}, late=1, diagnosed=3, peak={}, completed=[old], names={}, rationale="Best result after costs",
                      plan=dict(slots=[["lower_settle", 7], ["settle", 5]], cap=9, allocation=100),
                      holdout_results=dict(clean=44, rounds=48, delta="1.2000", arms=arms, verdict="Historical check only"),
                      forward_results=dict(verdict="Provisional · collecting new rounds", clean=402, rounds=431, target=1344, delta="1.1600", min_untied=10, arms=arms, day_sd=.4, regimes={})))


def analysts(base, ready):
    """The real analyst worker with pretend companies. Twelve mornings, then it keeps its clock in real time."""
    import test_analysts
    now = utc_now()
    test_analysts.START = (now - timedelta(days=11)).replace(hour=15, minute=5, second=0, microsecond=0) - timedelta(days=int(now.hour < 16))
    import analysts_preview as preview
    lab = preview.Clock(base, setattr, weekly_ideas=True)
    lab.respond = lambda model, task, sheet: test_analysts.good(sheet) if task == "daily_briefing" else test_analysts.one_idea(
        sheet, extra="time_of_day" if model == preview.OPUS else "none")
    for model in (preview.ASTRA, preview.OPUS, preview.FABLE):
        lab.switch(model, True)
    for day in range(12):
        lab.morning(day, clean=91 - day)
        for _ in range(3):
            lab.engine.step()
        if day < 11:
            lab.control.reveal(str((test_analysts.START + timedelta(days=day)).date()))
    lab.base, lab.live_from = utc_now(), time.monotonic()
    ready.set()
    while True:
        lab.engine.step()
        time.sleep(1)


def record(data):
    """New prices four times a second, and fresh stamps on the samples that no real worker writes here."""
    stop = threading.Event()
    threading.Thread(target=keep_fresh, args=(data, stop), daemon=True).start()
    Recorder(data).run(stop, paused=(data / "pause-prices").exists)


def keep_fresh(data, stop):
    kept = [("quiet/results.json", "as_of"), ("comparisons/results.json", "as_of"), ("lab/status.json", "at"), ("favorites/forward.json", "at"),
            ("favorites/history.json", "at"), ("maker/results.json", "as_of"), ("discovery/rounds.json", "at"), ("recipe-tests/report/compare.json", "at"), ("lab/recent.json", "at"),
            ("price-history/status.json", "at")]
    while not stop.wait(8):
        for name, key in kept:
            atomic(data / name, dict(read(data / name), **{key: utc_iso(utc_now())}))
        atomic(data / "discovery/brief.json", briefing(utc_now()))


def play(data):
    logging.disable(logging.ERROR)  # The sample has no account ledgers, so the comparison totals stay as invented.
    recipe_worker.run(data / "recipe-tests", data)


def prepare(base):
    started = time.monotonic()
    data = base / "data"
    fork = multiprocessing.get_context("fork")
    ready = fork.Event()
    fork.Process(target=analysts, args=(base, ready), daemon=True).start()
    if not ready.wait(90):
        raise SystemExit("The sample analysts did not start")
    now = utc_now()
    site_samples.legacy(data, now)
    past(data, now)
    atomic(data / "recipe-tests/report/compare.json", totals(now))
    atomic(data / "discovery/brief.json", briefing(now))
    fork.Process(target=record, args=(data,), daemon=True).start()
    fork.Process(target=play, args=(data,), daemon=True).start()
    print(f"Samples ready in {time.monotonic() - started:.0f} seconds", flush=True)
    return data


def settings(data, port=8110, host="127.0.0.1", **changes):
    return LabConfig(**dict(dict(data_dir=data, research_dir=None, cookie_secure=False, dashboard_username=USER, http_host=host, http_port=port,
                                 dashboard_password_hash=hash_password(PASSWORD), dashboard_session_secret=secrets.token_hex(32)), **changes))


if __name__ == "__main__":
    from kalshi_btc_lab.site.serve import main
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    main(settings(prepare(folder), int(sys.argv[2]) if len(sys.argv) > 2 else 8110, os.environ.get("DEMO_HOST", "127.0.0.1")))
