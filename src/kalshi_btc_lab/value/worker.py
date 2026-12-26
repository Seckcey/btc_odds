"""Networkless paper worker of the value recipes. Its inputs are read-only, and it cannot reach an exchange."""
from __future__ import annotations

from contextlib import closing
import fcntl
import logging
from pathlib import Path
import signal
import sys
import time

from ..favorites.recipes import ROUND
from ..lab_plan import boundary
from ..time_utils import utc_now
from .forward import Forward, near_minute
from .ledger import Ledger
from .report import Publisher

HOME = Path("/value")
INPUT = Path("/input")
LOG = logging.getLogger(__name__)
HEARTBEAT = 5


def run(home=HOME, root=INPUT):
    """Start with the next full game on the first run, and go on from there on every later one."""
    (home / "report").mkdir(exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with (home / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = utc_now()
        with closing(Ledger(home / "wallets.db", boundary(now) + ROUND, now)) as ledger:
            publisher = Publisher(ledger, home / "report")
            with closing(Forward(root, ledger, tell=publisher.tell)) as forward:
                report_at = 0.0
                while True:
                    state = None
                    try:
                        forward.step()
                    except Exception as exc:
                        LOG.error("Step failed (%s)", type(exc).__name__)
                        state = "Retrying after a problem"
                    busy = near_minute(utc_now())
                    if not busy and time.monotonic() >= report_at:
                        report_at = time.monotonic() + HEARTBEAT
                        try:
                            publisher.publish(state or forward.state, utc_now())
                        except OSError as exc:
                            LOG.error("Report not saved (%s)", type(exc).__name__)
                    time.sleep(.5 if not forward.game else .035 if busy else .25)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
