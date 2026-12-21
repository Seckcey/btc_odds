"""Owner choices in an append-only log. The web app writes it and the worker only reads it.

Current switches are derived from the log, so history and state cannot disagree. Only the
signed-in owner can write, so entries carry no username and the worker never receives one.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from ..time_utils import utc_iso, utc_now
from .catalog import MODELS, seat

ALL = "all"
# Every column the queries below rely on. `_check` refuses a log that lacks any of them.
TABLES = {"changes": "revision,at,target,value", "reviews": "id,at,recipe,decision,reason",
          "ratings": "label,at,day,score", "reveals": "day,at"}
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS changes(revision INTEGER PRIMARY KEY, at TEXT NOT NULL,"
    " target TEXT NOT NULL, value INTEGER NOT NULL CHECK(value IN(0,1)))",
    "CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, at TEXT NOT NULL,"
    " recipe TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS ratings(label TEXT PRIMARY KEY, at TEXT NOT NULL,"
    " day TEXT NOT NULL, score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5))",
    "CREATE TABLE IF NOT EXISTS reveals(day TEXT PRIMARY KEY, at TEXT NOT NULL)",
    *(f"CREATE TRIGGER IF NOT EXISTS {table}_{verb.lower()} BEFORE {verb} ON {table}"
      " BEGIN SELECT RAISE(ABORT,'append only'); END" for table in TABLES for verb in ("UPDATE", "DELETE")),
)


class ControlError(Exception):
    """The log could not be read or written. The change did not take effect."""


class Conflict(Exception):
    """Another change landed first."""


@dataclass(frozen=True)
class State:
    changes: tuple = ()  # (revision, at, target, value) in order

    @property
    def revision(self):
        return self.changes[-1][0] if self.changes else 0

    def _last(self, target, until):
        # A new model version keeps the choice saved under the ID it replaced. The old ID itself is never on.
        names = seat(target) if target in MODELS else (ALL,) if target == ALL else ()
        for revision, at, name, value in reversed(self.changes):
            if name in names and (until is None or at <= until):
                return revision, bool(value)
        # Models start off. The overall control starts running.
        return 0, target == ALL

    def on(self, target, until=None):
        return self._last(target, until)[1]

    def ticket(self, model, until=None):
        """Identify this exact switch state. Any off and on cycle issues a new ticket."""
        (own, enabled), (shared, running) = self._last(model, until), self._last(ALL, until)
        return f"{own}.{shared}" if enabled and running else None


def _empty(db):
    """True only for a log without a single page, which is how a save that never finished leaves a new one.

    A damaged log still has pages, so it is never mistaken for a new one. Ask before a write
    transaction begins, because SQLite counts the first page as soon as one is open.
    """
    return db.execute("PRAGMA page_count").fetchone()[0] == 0


def _check(db):
    """Raise an SQLite error unless every table and column is there, whichever ones the caller needs.

    Without this a log that lost one table could still switch analysts on while the page that turns
    them off fails. Run it inside the caller's transaction. It reads at most one row per table.
    """
    for table, columns in TABLES.items():
        db.execute(f"SELECT {columns} FROM {table} LIMIT 1").fetchall()


class Control:
    def __init__(self, folder: Path, *, recover=False):
        """Only the dashboard may set `recover`. The worker never opens the log for writing."""
        self.path = Path(folder) / "control.db"
        # A stop in the middle of a save leaves a journal that only a writable connection can roll back.
        # Mode rw does that and nothing more. It never creates the file, and no read adds a table or a row.
        self.modes = ("ro", "rw") if recover else ("ro",)

    def _read(self, *queries):
        if not self.path.exists():
            return [[] for _ in queries]
        for mode in self.modes:
            try:
                with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=2)) as db:
                    db.execute("BEGIN")
                    if _empty(db):
                        return [[] for _ in queries]
                    _check(db)
                    return [db.execute(q).fetchall() for q in queries]
            except (sqlite3.Error, OSError):
                continue
        raise ControlError("unreadable")

    @contextmanager
    def _write(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=2, isolation_level=None)) as db:
                db.execute("PRAGMA synchronous=FULL")
                if _empty(db):
                    # Commit the tables on their own, so a refused first change still leaves a readable log.
                    # A log with pages is never extended, because a missing table there means damage.
                    db.execute("BEGIN IMMEDIATE")
                    for statement in SCHEMA:
                        db.execute(statement)
                    db.execute("COMMIT")
                db.execute("BEGIN IMMEDIATE")
                try:
                    _check(db)  # A damaged log takes no change at all, not even in a table that still works.
                    yield db
                    db.execute("COMMIT")
                finally:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
        except (sqlite3.Error, OSError):
            raise ControlError("not saved") from None

    def state(self):
        return State(tuple(self._read("SELECT revision,at,target,value FROM changes ORDER BY revision")[0]))

    def feedback(self):
        """Return reviews by recipe, scores by label and the days with names shown."""
        reviews, ratings, reveals = self._read(
            "SELECT recipe,id,at,decision,reason FROM reviews ORDER BY id",
            "SELECT label,score FROM ratings", "SELECT day FROM reveals")
        history = {}
        for recipe, number, at, decision, reason in reviews:
            history.setdefault(recipe, []).append(dict(id=number, at=at, decision=decision, reason=reason))
        return history, dict(ratings), {row[0] for row in reveals}

    def switch(self, target, value, revision):
        """Turning on needs the latest revision. Turning off always wins, even from an old page."""
        if target != ALL and target not in MODELS:
            raise ValueError("Unknown analyst")
        with self._write() as db:
            now = State(tuple(db.execute("SELECT revision,at,target,value FROM changes ORDER BY revision")))
            if now.on(target) == value:
                return
            if value and revision != now.revision:
                raise Conflict
            # Keep timestamps in log order if the host clock steps back.
            at = max(utc_iso(utc_now()), now.changes[-1][1] if now.changes else "")
            db.execute("INSERT INTO changes VALUES(?,?,?,?)", (now.revision + 1, at, target, int(value)))

    def review(self, recipe, decision, reason, seen):
        with self._write() as db:
            last = db.execute("SELECT coalesce(max(id),0) FROM reviews WHERE recipe=?", (recipe,)).fetchone()[0]
            if last != seen:
                raise Conflict
            db.execute("INSERT INTO reviews(at,recipe,decision,reason) VALUES(?,?,?,?)", (utc_iso(), recipe, decision, reason))

    def rate(self, day, label, score):
        """A score counts only while names are hidden, and only once.

        The write lock covers the check, so a score cannot slip in behind a reveal.
        """
        with self._write() as db:
            if (db.execute("SELECT 1 FROM reveals WHERE day=?", (day,)).fetchone() or
                    db.execute("SELECT 1 FROM ratings WHERE label=?", (label,)).fetchone()):
                raise Conflict
            db.execute("INSERT INTO ratings VALUES(?,?,?,?)", (label, utc_iso(), day, score))

    def reveal(self, day):
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO reveals VALUES(?,?)", (day, utc_iso()))
