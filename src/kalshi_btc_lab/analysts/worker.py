"""Optional outbound worker. It reads one summary, the owner's switches and its own setup folder."""
from __future__ import annotations

from contextlib import closing
import logging
from pathlib import Path
import time

from .control import Control
from .engine import Engine
from .provision import load

LOG = logging.getLogger(__name__)


def run(home=Path("/analysts"), source=Path("/input/discovery/brief.json"),
        control=Path("/control"), setup=Path("/run/analysts")):
    import fcntl
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with (home / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(Engine(home, source, Control(control), lambda: load(setup))) as engine:
            while True:
                try:
                    delay = engine.step()
                except Exception as exc:
                    # The type is enough to diagnose. Never log provider text, paths or credentials.
                    LOG.error("Analyst step failed (%s)", type(exc).__name__)
                    delay = 30
                time.sleep(delay)


if __name__ == "__main__":
    run()
