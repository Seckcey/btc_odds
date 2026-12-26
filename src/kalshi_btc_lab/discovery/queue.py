"""One transactional cursor per cohort. Research owns this SQLite file exclusively."""
from __future__ import annotations

import gzip
import json
import sqlite3
import zlib

from ..lab_plan import PERIOD, boundary
from ..time_utils import parse_utc, utc_iso, utc_now
from .design import FORWARD, HOLD, TRAIN, VERSION, encode, protocol, scenarios, singles
from .evidence import validation
from .execution import replay
from .selection import search
from .source import Unusable, first_delay, screen

LIMIT = 1_800_000_000
LENGTH = dict(discovery=TRAIN, holdout=HOLD, forward=FORWARD)
INTERRUPTED = "Interrupted by an update"


def connect(home):
    db = sqlite3.connect(home / "research.db", timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute(f"PRAGMA max_page_count={LIMIT // db.execute('PRAGMA page_size').fetchone()[0]}")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS cohorts(
      id INTEGER PRIMARY KEY, version TEXT NOT NULL, protocol TEXT NOT NULL, start TEXT NOT NULL,
      frozen TEXT, plan TEXT, rationale TEXT, forward TEXT, trials BLOB, verdict TEXT);
    CREATE TABLE IF NOT EXISTS rounds(
      cohort INTEGER NOT NULL, stage TEXT NOT NULL, ordinal INTEGER NOT NULL,
      opened TEXT NOT NULL UNIQUE, payload BLOB NOT NULL,
      PRIMARY KEY(cohort,stage,ordinal));
    """)
    return db


def cohort(db, now):
    last = db.execute("SELECT * FROM cohorts ORDER BY id DESC LIMIT 1").fetchone()
    if last and not last["verdict"] and last["version"] == VERSION:
        return dict(last)
    number = last["id"] + 1 if last else 1
    # Only a first installation uses a historical seed. Never recycle evidence.
    seen = db.execute("SELECT max(opened) FROM rounds").fetchone()[0]
    start = parse_utc(seen) + PERIOD if seen else boundary(now) - PERIOD * (TRAIN + HOLD + 1)
    with db:
        # A trial cannot go on under other rules. Its rounds stay on file, and the next trial starts after them.
        db.execute("UPDATE cohorts SET verdict=? WHERE verdict IS NULL", (encode(dict(verdict=INTERRUPTED)),))
        db.execute("INSERT INTO cohorts(id,version,protocol,start) VALUES(?,?,?,?)",
                   (number, VERSION, encode(protocol(number)), utc_iso(start)))
    return dict(db.execute("SELECT * FROM cohorts WHERE id=?", (number,)).fetchone())


def pack(value):
    return zlib.compress(encode(value).encode())


def unpack(payload):
    return json.loads(zlib.decompress(payload))


def history(db, c, stage):
    return [unpack(row[0]) for row in db.execute(
        "SELECT payload FROM rounds WHERE cohort=? AND stage=? ORDER BY ordinal", (c["id"], stage))]


def calendar(c):
    return dict(LENGTH, forward=json.loads(c["protocol"])["forward"])


def position(db, c):
    for stage, count in calendar(c).items():
        n = db.execute("SELECT count(*) FROM rounds WHERE cohort=? AND stage=?", (c["id"], stage)).fetchone()[0]
        if stage == "discovery" and n == count and not c["plan"]:
            return "freeze", n, None
        if n < count:
            start = parse_utc(c["forward"] if stage == "forward" else c["start"])
            if stage == "holdout":
                start += TRAIN * PERIOD
            return stage, n, start + n * PERIOD
    return "complete", 0, None


def previous(db, c, stage):
    wallets = {}
    for row in db.execute("SELECT payload FROM rounds WHERE cohort=? AND stage=? ORDER BY ordinal DESC",
                          (c["id"], stage)):
        item = unpack(row[0])
        if "results" in item:
            for name, result in item["results"].items():
                wallets.setdefault(name, result["wallet"])
            if not item.get("arm_exclusions"):
                break
    return wallets


def advance(db, root, now, checkpoint):
    c = cohort(db, now)
    stage, ordinal, opened = position(db, c)
    if stage == "complete":
        decision = validation(history(db, c, "forward"), json.loads(c["protocol"])["alpha"],
                              prospective=True, target=calendar(c)["forward"])
        with db:
            db.execute("UPDATE cohorts SET verdict=? WHERE id=?", (encode(decision), c["id"]))
        return True
    if stage == "freeze":
        trials, plan, rationale = search(history(db, c, "discovery"), c["id"])
        # The first prospective market opens strictly after durable selection.
        frozen = utc_now()
        future = max(boundary(frozen) + 2 * PERIOD, parse_utc(c["start"]) + (TRAIN + HOLD) * PERIOD)
        with db:
            db.execute("UPDATE cohorts SET frozen=?,plan=?,rationale=?,forward=?,trials=? WHERE id=? AND plan IS NULL",
                       (utc_iso(frozen), encode(plan), rationale, utc_iso(future), pack(trials), c["id"]))
        return True
    if opened + 2 * PERIOD > now:
        return False
    item = screen(root, opened, 1)[0]
    item["first_delay"] = first_delay(root, item)
    if not item["reasons"]:
        if stage == "discovery":
            specs = dict(singles())
        else:
            specs = scenarios(json.loads(c["plan"]), opened - ordinal * PERIOD,
                              opened, previous(db, c, stage))
        try:
            outcome = replay(root, item["market"], specs, checkpoint)
            checkpoint()
            item.update(outcome)
        except Unusable as exc:
            item["reasons"].append(str(exc))
        except (EOFError, gzip.BadGzipFile, zlib.error, ArithmeticError, ValueError, TypeError, KeyError, IndexError):
            item["reasons"].append("Malformed book or invalid simulation")
    with db:
        db.execute("INSERT INTO rounds VALUES(?,?,?,?,?)", (c["id"], stage, ordinal, item["open"], pack(item)))
    return True
