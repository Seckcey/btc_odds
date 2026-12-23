"""Starts a practice reader and gets it past SQLite's false alarm about a read-only database.

Compose runs it as `python -m kalshi_btc_lab.start_reader quiet_worker`. The readers may not write in the recorder's folder.
If the recorder saves something exactly while SQLite looks up where the newest data is, the half-done save can look like
damage that SQLite may not repair: "attempt to write a readonly database". Nothing is damaged, and the same question works a
moment later. The image's SQLite 3.46 gives up there, which ended the reader in mid-game, or cost a recipe test the game.
SQLite 3.55 looks again by itself.

The readers' own files are rules of running studies, so this can't go in there. It changes no rule: a reader asks the same
question about the same moment and gets its answer a little later. No study's code covers this file either. Ask the owner
before a change to it reaches a running study.

Apex Live's price reader opens the recorder's database through `retrying` too. There a change reaches real money. Recipe
tests copy what Live does with the recorder's answers, so both must ask again the same way.
"""
from __future__ import annotations

from importlib import import_module
import logging
import sqlite3
import sys
import time

LOG = logging.getLogger(__name__)
READERS = ("quiet_worker", "quiet_trial_worker", "lab_worker", "recipe_tests.worker")
# What SQLite says about a half-done save. A real attempt to write has the same words but another code.
FALSE_ALARMS = (sqlite3.SQLITE_READONLY_RECOVERY, sqlite3.SQLITE_READONLY_CANTINIT)
TRIES = 5
PAUSE = .02  # Seconds. All tries together take far less than the 1.5 seconds after which a price is too old.


class Retrying:
    """The recorder's database as the reader opened it. Every error except a false alarm comes through at once."""

    def __init__(self, db):
        self.db = db

    def __getattr__(self, name):
        return getattr(self.db, name)

    # Only the start of an answer can fail this way. Its other rows come from the same moment.
    def execute(self, *question):
        for _ in range(TRIES - 1):
            try:
                return self.db.execute(*question)
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", None) not in FALSE_ALARMS:
                    raise
                LOG.warning("SQLite could not read the recorder's data just then (%s). Asking again.", error.sqlite_errorname)
            time.sleep(PAUSE)
        return self.db.execute(*question)  # Real damage lasts. Then this error ends the reader, as before.


def retrying(open_reader):
    return lambda root: Retrying(open_reader(root))


def main(args):
    if len(args) != 1 or args[0] not in READERS:
        sys.exit(f"Name the reader to start: {', '.join(READERS)}")
    worker = import_module(f"{__package__}.{args[0]}")
    worker.open_reader = retrying(worker.open_reader)
    worker.run()


if __name__ == "__main__":
    main(sys.argv[1:])
