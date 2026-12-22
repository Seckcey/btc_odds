"""Runs recipe tests in a container with no network. One price reader feeds them all, and each keeps its own wallet."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
import fcntl
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from ..lab_plan import PERIOD, atomic, boundary
from ..quiet_worker import INPUT, Tape, current_market, open_reader, publish, rotate_accounts, settle_open
from ..time_utils import parse_utc, utc_iso, utc_now
from .compare import compare
from .engine import Game, Test
from .game import Board, recorder_file
from .plan import RULES, final_end, plans

LOG = logging.getLogger(__name__)
FIRST = "accounts.json"  # The first practice accounts, copied so the website never needs their folder.
HOME = Path("/recipe-tests")
GAP = Path("/tmp/recipe-tests-gap.json")  # The reader's own gap marker. Nothing reads it.
TROUBLE = (OSError, sqlite3.Error, ArithmeticError, ValueError, KeyError)


class Worker:
    def __init__(self, home=HOME, root=INPUT, now=None):
        self.home, self.root, self.boot = home, root, now or utc_now()
        self.inbox, self.report = home / "inbox", home / "report"
        self.inbox.mkdir(exist_ok=True)
        self.report.mkdir(exist_ok=True)
        self.tape, self.game, self.markets, self.opened = Tape(), None, None, None
        self.tests = {}
        self.retry = {}
        self.blind = False

    def close(self):
        self.tape.close()
        for test in self.tests.values():
            test.close()
        if self.markets is not None:
            self.markets.close()

    # The recorder's database can be missing or restarting. Say so, wait, and carry on by itself.
    def reader(self):
        # A replaced file would otherwise answer from the old copy forever, with no error.
        now = recorder_file(self.root)
        if self.markets is not None and now != self.opened:
            self.markets.close()
            self.markets = None
        if self.markets is None:
            self.markets, self.opened = open_reader(self.root), now
        return self.markets

    def lost(self):
        if not self.blind:
            LOG.warning("The recorder's data is unavailable. Trying again every second.")
        self.blind = True
        try:
            if self.markets is not None:
                self.markets.close()
        except sqlite3.Error:
            pass
        self.markets = None

    def load(self, now):
        for plan in plans(self.inbox):
            if plan["id"] not in self.tests:
                try:
                    self.tests[plan["id"]] = Test(self.home, plan, now)
                except TROUBLE:
                    if plan["id"] not in self.retry:
                        LOG.exception("Test %s could not be opened. Trying again.", plan["id"])
                    self.retry[plan["id"]] = utc_iso(now)
                else:
                    self.retry.pop(plan["id"], None)

    def playing(self):
        return [t for t in self.tests.values() if not t.finished]

    def drain(self):
        if self.game and not self.game.halted and not self.blind:
            self.tape.drain(self.game, self.root / "raw", GAP)

    def step(self, now):
        """Open, close and settle games. Runs about once a second. Prices are read far more often in drain()."""
        self.load(now)
        for test in self.playing():
            test.end = final_end(self.inbox, test.plan)
        game = self.game
        if game and game.close <= now:
            if not game.ready_to_rotate(self.tape, self.root / "raw", GAP, now):
                return False
            self.tape.close()
            self.game = None
            rotate_accounts(game.accounts, now, None)
            for test in self.playing():
                if test.plays(game.opened):
                    test.collect(game.book.ticker, game.close, game if test.joined(game) else None)
            # A new connection for each game notices a replaced or restarted recorder.
            if self.markets is not None:
                self.markets.close()
                self.markets = None
        for test in self.playing():
            test.give_up(now)
        try:
            market = self.market(now)
            markets = self.reader()
            if self.game:
                self.recheck(market, now)
            else:
                opened = parse_utc(market["open_time"]) if market else None
                slots = [s for t in self.playing() if market and t.plays(opened) for s in t.slots]
                if slots:
                    self.game = Game(market, slots, started_at=self.boot)
            for test in self.playing():
                settle_open(markets, test.slots, now, self.game)
        except sqlite3.Error:
            self.lost()
        for test in self.playing():
            test.settle_late(now)
        self.write(now)
        return True

    def market(self, now):
        """The game open for trading. Without an answer, no price can be trusted, so waiting checks are dropped like Live's."""
        try:
            found = current_market(self.reader(), now)
            self.blind = False
            return found
        except sqlite3.Error:
            if self.game:
                self.game.gap(now)
            raise

    def recheck(self, market, now):
        """Live asks every second whether its game is still open and unchanged. So does every recipe test."""
        game = self.game
        if market == game.market and not game.halted:
            return
        if not game.halted:
            LOG.warning("%s changed or closed early. Nothing more is bought in it.", game.book.ticker)
            game.halt(now)
            self.tape.close()
        if market and market["ticker"] == game.book.ticker:
            self.game = game.reopen(market, now)

    def write(self, now):
        """Save finished games. The price reader keeps going, and one test's trouble never stops another."""
        jobs = []
        for test in self.playing():
            due = test.due(now, self.game)
            if due and not (test.trouble and now < test.trouble):
                jobs.append((test, *due))
        if not jobs:
            return
        with ThreadPoolExecutor(max_workers=1) as writer:
            for test, through, finished in jobs:
                job = writer.submit(test.publish, through, finished, now)
                while not wait([job], timeout=.035).done:
                    self.drain()
                try:
                    job.result()
                    test.trouble = None
                except TROUBLE:
                    LOG.exception("Test %s could not save its results. Trying again.", test.plan["id"])
                    test.trouble = now + PERIOD / 60
                if test.finished:
                    test.close()

    def status(self, now):
        game = self.game
        rows = []
        for test in sorted(self.tests.values(), key=lambda t: (t.plan["created"], t.plan["id"]), reverse=True):
            row = dict(id=test.plan["id"], state=test.state(now), finished=test.finished, plan=test.plan)
            if not test.finished:
                row.update(end=utc_iso(test.end), **test.live(game))
            rows.append(row)
        return dict(at=utc_iso(now), rules=RULES, ticker=game.book.ticker if game else None,
                    quote=utc_iso(game.last) if game and game.last else None, tests=rows, unopened=sorted(self.retry))

    def watch(self, now):
        if self.game and self.game.last:
            for test in self.playing():
                if test.joined(self.game):
                    for slot in test.slots:
                        slot.watch(self.game, now)


def repeat(stop, every, work, problem):
    """A helper thread that never takes the recipe tests down with it."""
    failing = False
    while not stop.is_set():
        start = time.monotonic()
        try:
            work()
            failing = False
        except Exception:
            if not failing:
                LOG.exception(problem)
            failing = True
        stop.wait(max(.05, every - (time.monotonic() - start)))


def board_thread(stop, root, report):
    board = Board(root, report)
    try:
        repeat(stop, 1, lambda: board.publish(utc_now()), "The current game could not be written.")
    finally:
        board.close()


class Totals:
    """Once a game, two minutes in, when the accounts have written down the last one."""

    def __init__(self, root, report):
        self.root, self.report, self.done, self.again = root, report, None, 0

    def __call__(self):
        now = utc_now()
        if self.done == boundary(now) or time.monotonic() < self.again or (self.done and (now - boundary(now)).total_seconds() < 120):
            return
        self.again = time.monotonic() + 60  # A failed try waits a minute.
        atomic(self.report / "compare.json", compare(self.root, now))
        self.done = boundary(now)


def copy_accounts(root, report):
    """The first accounts publish next to their ledger and prices. The website gets this one file and nothing else."""
    publish(report / FIRST, json.loads((root / "quiet/results.json").read_bytes()))


def run(home=HOME, root=INPUT):
    logging.basicConfig(level=logging.INFO)
    with ExitStack() as stack:
        lock = stack.enter_context((home / "worker.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker = Worker(home, root)
        stack.callback(worker.close)
        stop = threading.Event()
        helpers = [threading.Thread(target=board_thread, args=(stop, root, worker.report), daemon=True),
                   threading.Thread(target=repeat, args=(stop, 5, lambda: copy_accounts(root, worker.report), "The first accounts could not be copied. Trying again."), daemon=True),
                   threading.Thread(target=repeat, args=(stop, 5, Totals(root, worker.report), "Comparisons could not be updated. Trying again."), daemon=True)]
        for helper in helpers:
            helper.start()
        stack.callback(lambda: [h.join(3) for h in helpers])
        stack.callback(stop.set)
        due = 0
        while True:
            if time.monotonic() >= due:
                now = utc_now()
                rotated = worker.step(now)
                due = time.monotonic() + (1 if rotated else 0)
                if rotated:
                    worker.watch(now)
                    publish(worker.report / "status.json", worker.status(utc_now()))
            worker.drain()
            time.sleep(.035 if worker.game else .25)


if __name__ == "__main__":
    run()
