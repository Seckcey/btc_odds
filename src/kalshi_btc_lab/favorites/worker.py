"""Networkless paper worker. Forward games run here and the history replay runs in a low-priority child process.

Each process owns one ledger. The inputs are mounted read-only, and nothing here can reach an exchange.
"""
from __future__ import annotations

from contextlib import closing
import fcntl
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

from ..lab_plan import boundary
from ..time_utils import parse_utc, utc_iso, utc_now
from .forward import Forward, near_cutoff
from .history import History
from .ledger import Ledger
from .recipes import ROUND
from .report import Publisher
from .source import next_cutoff

HOME = Path("/favorites")
INPUT = Path("/input")
LOG = logging.getLogger(__name__)
HEARTBEAT = 5
RESTART = 60


class Pace:
    """Let the history replay give way without losing its place."""

    def __init__(self, home, publisher):
        self.home, self.publisher = home, publisher
        self.published = 0.0

    def obstacle(self):
        if (self.home / "PAUSE").exists():
            return "Paused by operator"
        if near_cutoff(utc_now(), before=45, after=12):
            return "Yielding to the live cutoff"
        if os.getloadavg()[0] >= 3.5:
            return "Yielding to other work"
        if shutil.disk_usage(self.home).free < 2**31:
            return "Storage limit · paused"
        return None

    def __call__(self):
        while reason := self.obstacle():
            self.report(reason)
            time.sleep(HEARTBEAT)
        if time.monotonic() - self.published >= 30:
            self.report("Replaying recorded games")

    def report(self, state):
        self.published = time.monotonic()
        self.publisher.publish(state, utc_now())


def replay_history(home, root, end):
    os.nice(15)
    with (home / "history.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(Ledger(home / "history.db", "history", end, utc_now())) as ledger:
            pace = Pace(home, Publisher(ledger, home / "report"))
            history = History(root, ledger, pace)
            while True:
                progress = False
                try:
                    pace()
                    progress = history.step(utc_now())
                    state = history.state
                except Exception as exc:
                    # Report the kind of problem only. The unfinished game is judged again from the start.
                    LOG.error("History paused (%s)", type(exc).__name__)
                    state = "Retrying after a problem"
                try:
                    pace.report(state)
                except OSError as exc:
                    LOG.error("History report not saved (%s)", type(exc).__name__)
                if not progress:
                    time.sleep(30)


def start_history(end):
    return subprocess.Popen([sys.executable, "-m", "kalshi_btc_lab.favorites.worker", "history", utc_iso(end)])


def run(home=HOME, root=INPUT):
    """Start the forward experiment at the next full game on the first run, and resume it on every later one."""
    (home / "report").mkdir(exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    child = None
    with (home / "forward.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = utc_now()
        with closing(Ledger(home / "forward.db", "forward", boundary(now) + ROUND, now)) as ledger, \
                closing(Forward(root, ledger)) as forward:
            publisher = Publisher(ledger, home / "report")
            child_at = report_at = 0.0
            try:
                while True:
                    state = None
                    try:
                        forward.step()
                    except Exception as exc:
                        LOG.error("Forward step failed (%s)", type(exc).__name__)
                        state = "Retrying after a problem"
                    now = utc_now()
                    if not near_cutoff(now):
                        if time.monotonic() >= report_at:
                            report_at = time.monotonic() + HEARTBEAT
                            try:
                                following = max(next_cutoff(now), next_cutoff(ledger.boundary))
                                publisher.publish(state or forward.state, now, next_cutoff=utc_iso(following))
                            except OSError as exc:
                                LOG.error("Forward report not saved (%s)", type(exc).__name__)
                        if (child is None or child.poll() is not None) and time.monotonic() >= child_at:
                            child_at = time.monotonic() + RESTART
                            child = start_history(ledger.boundary)
                    time.sleep(.035 if near_cutoff(now) else .25 if forward.watch else .5)
            finally:
                if child is not None:
                    child.terminate()


def main(args):
    logging.basicConfig(level=logging.INFO)
    if args[:1] == ["history"]:
        replay_history(HOME, INPUT, parse_utc(args[1]))
    else:
        run()


if __name__ == "__main__":
    main(sys.argv[1:])
