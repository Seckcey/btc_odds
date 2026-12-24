"""Saves the price history of finished games. It has no network, reads the recorder's files read-only and gives way to everything else.

New games come first, then older recordings, newest first. A stop at any moment costs only the game it was working on.
"""
from __future__ import annotations

from contextlib import closing
import fcntl
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import time

from ..favorites.source import NotReady, official
from ..lab_plan import atomic
from ..time_utils import utc_iso, utc_now
from .game import Game, build, record
from .layout import LENGTH
from .recordings import SECOND, Index, first_day, iso, markets, micros, outcomes, ready
from .store import Store

HOME = Path("/price-history")
INPUT = Path("/input")
LOG = logging.getLogger(__name__)
ROUND = LENGTH * SECOND
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR
BUSY = 3.5
FREE = 2**31
HEARTBEAT, IDLE = 30, 10  # Seconds.


class Worker:
    def __init__(self, home, root):
        self.home, self.root = home, root
        (home / "report").mkdir(parents=True, exist_ok=True)
        self.store, self.index = Store(home), Index(root)
        self.done = {micros(opened) for opened in self.store.games}
        self.later = {}  # Games that could not be done: when to try again, and how often it failed.
        self.state, self.waiting, self.published = "Starting", 0, None

    def close(self):
        self.store.close()

    def step(self, now):
        """Do one piece of work. True if it saved something, so that there may be more to do at once."""
        at = micros(utc_iso(now))
        if (self.home / "PAUSE").exists():
            return self.rest("Paused by the file PAUSE")
        if shutil.disk_usage(self.home).free < FREE:
            return self.rest("Stopped because less than 2 GB of the disk is free")
        if self.settle(at):
            return True
        unfinished = trouble = False
        for opened in self.missing(at):
            again, tries = self.later.get(opened, (0, 0))
            if again > at:
                unfinished, trouble = True, trouble or tries > 0
                continue
            new = at - opened - ROUND < HOUR
            if not new and os.getloadavg()[0] >= BUSY:
                return self.rest("Older recordings wait because the computer is busy")
            self.state = "Saving a new game" if new else "Saving older recordings"
            try:
                game = self.one(opened, at)
                game.record["made_at"] = iso(at)
                self.store.save(game)
            except NotReady:
                self.later[opened] = at + MINUTE, tries
                unfinished = True
            except Exception as exc:
                # Only the kind of problem, never the data. The next step goes on with another game. Trying them all in this one could
                # take very long, for example while somebody holds the database open.
                LOG.error("Game not saved (%s)", type(exc).__name__)
                self.later[opened] = at + min(MINUTE * 2**tries, HOUR), min(tries + 1, 10)
                return self.rest("Trying a game again after a problem")
            else:
                self.done.add(opened)
                self.later.pop(opened, None)
                self.waiting -= 1
                return True
        return self.rest("Trying a game again after a problem" if trouble else "Waiting for the recorder to finish a game" if unfinished else "Up to date")

    def rest(self, state):
        self.state = state
        return False

    def missing(self, at):
        """The opening times of all closed quarter hours that have no row yet, newest first."""
        days = [day for day in (first_day(self.root), min(self.done, default=None)) if day is not None]
        if not days:
            self.waiting = 0
            return []
        found = [opened for opened in range(at // ROUND * ROUND - ROUND, min(days) - 1, -ROUND) if opened not in self.done]
        self.waiting = len(found)
        return found

    def one(self, opened, at):
        """Rebuild one game. For the first hour the recorder may still learn about a game that it missed."""
        age = at - opened - ROUND
        found = markets(self.root, opened)
        if len(found) != 1:
            if age < HOUR:
                raise NotReady
            return Game(record(opened))
        packed = ready(self.root, found[0])
        if packed is None and age < HOUR or packed is False and age < DAY:
            raise NotReady
        return build(self.root, found[0], self.publish_soon, self.index)

    def settle(self, at):
        """Save the results that have become official. They go into a file of their own."""
        tickers = sorted(self.store.unsettled, key=self.store.unsettled.get, reverse=True)[:500]
        if not tickers:
            return False
        try:
            found = []
            for row in outcomes(self.root, tickers):
                result, settled = official(row)
                value = row["expiration_value_text"]
                # The time and the final average can follow a little later than the winner.
                if result and (settled and value or at - micros(row["close_time"]) > DAY):
                    found.append(dict(ticker=row["ticker"], result="up" if result == "yes" else "down", settlement_value=float(value) if value else None,
                                      settled_at=utc_iso(settled) if settled else None, seen_at=iso(at), volume=float(row["volume_fp"]) if row["volume_fp"] else None))
            if found:
                self.store.settle(found)
            return bool(found)
        except Exception as exc:
            LOG.error("Results not saved (%s)", type(exc).__name__)
            return False

    # How far it is

    def publish(self):
        self.published = time.monotonic()
        saved = self.store.games
        try:
            atomic(self.home / "report/status.json", dict(at=utc_iso(utc_now()), state=self.state, saved=len(saved), waiting=self.waiting,
                                                         newest=max(saved, default=None), oldest=min(saved, default=None)))
        except OSError as exc:
            LOG.error("Status not saved (%s)", type(exc).__name__)

    def publish_soon(self):
        if self.published is None or time.monotonic() - self.published >= HEARTBEAT:
            self.publish()


def run(home=HOME, root=INPUT):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.nice(15)
    with (home / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(Worker(home, root)) as worker:
            worker.publish()
            while True:
                saved = worker.step(utc_now())
                if not saved:
                    worker.publish()
                    time.sleep(IDLE)
                else:
                    worker.publish_soon()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
