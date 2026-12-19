"""Display-only observations. No writes to any trading ledger."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from .time_utils import parse_utc, utc_iso

LOG = logging.getLogger(__name__)


class PracticeHealth:
    def __init__(self, folder: Path):
        self.path = folder / "observations.sqlite3"
        self.db = None
        self.retry_after = 0
        # This baseline belongs to the in-memory round, not the SQLite connection.
        self.previous = self.base = None

    def _open(self):
        # A locked or unwritable metrics file must never hold up price handling.
        self.db = sqlite3.connect(self.path, timeout=0)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS rounds(
              ticker TEXT PRIMARY KEY, first_seen TEXT, samples INTEGER, gaps INTEGER,
              delayed INTEGER, reconnects INTEGER, pause REAL, partial INTEGER);
            CREATE TABLE IF NOT EXISTS missed(
              account TEXT, ticker TEXT, PRIMARY KEY(account,ticker));
            CREATE TABLE IF NOT EXISTS changed_signal(
              account TEXT, ticker TEXT, PRIMARY KEY(account,ticker));
        """)
        self.since = None
        self.counts = dict(self.db.execute("SELECT account,count(*) FROM missed GROUP BY account"))
        self.changed = dict(self.db.execute("SELECT account,count(*) FROM changed_signal GROUP BY account"))
        self.cash_rounds = set(self.db.execute("SELECT account,ticker FROM missed"))
        self.changed_rounds = set(self.db.execute("SELECT account,ticker FROM changed_signal"))

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def observe(self, current, now=None):
        if not current:
            return {}
        if time.monotonic() < self.retry_after:
            return {"unavailable": True}
        try:
            if self.db is None:
                self._open()
            return self._record(current, now)
        except (sqlite3.Error, OSError):
            LOG.warning("Practice statistics unavailable. Retrying in 60 seconds.")
            self.retry_after = time.monotonic() + 60
            self.close()
            return {"unavailable": True}

    def _record(self, current, now):
        t = current.book.ticker
        if current is not self.previous:
            self.base = self.db.execute(
                "SELECT samples,gaps,delayed,reconnects,pause,partial FROM rounds WHERE ticker=?", (t,)
            ).fetchone() or (0, 0, 0, 0, 0, 0)
            self.previous = current
        b = self.base
        pause = max(b[4], current.longest_pause)
        if now is not None:
            end = min(now, parse_utc(current.market["close_time"]))
            pause = max(pause, (end - (current.last_sample or current.observed_from)).total_seconds())
        totals = (b[0]+current.samples, b[1]+current.gaps, b[2]+current.delayed,
                  b[3]+current.reconnects, pause, int(b[5] or not current.complete))
        with self.db:
            self.db.execute("""
                INSERT INTO rounds VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(ticker) DO UPDATE SET samples=excluded.samples,gaps=excluded.gaps,
                delayed=excluded.delayed,reconnects=excluded.reconnects,pause=excluded.pause,partial=excluded.partial
            """, (t, utc_iso(now), *totals))
            for account in current.accounts:
                # A price can fall back within budget later in the same round.
                # Count a skipped signal at most once, and remove it on an attempt.
                key = account.id
                attempted = f"{key}:{t}" in account.broker.episodes
                pair = key, t
                if pair in self.changed_rounds and attempted:
                    self.db.execute("DELETE FROM changed_signal WHERE account=? AND ticker=?", (key,t))
                    self.changed[key] -= 1
                    self.changed_rounds.remove(pair)
                elif (pair not in self.changed_rounds and not attempted and account.ticker == t
                      and getattr(account, "missed_check", False)):
                    self.db.execute("INSERT INTO changed_signal VALUES(?,?)", (key,t))
                    self.changed[key] = self.changed.get(key, 0) + 1
                    self.changed_rounds.add(pair)
                if pair in self.cash_rounds:
                    if attempted:
                        self.db.execute("DELETE FROM missed WHERE account=? AND ticker=?", (key,t))
                        self.counts[key] -= 1
                        self.cash_rounds.remove(pair)
                elif (not attempted and account.ticker == t and
                      (account.state == "low_cash" or getattr(account, "skipped_cash", False))):
                    self.db.execute("INSERT INTO missed VALUES(?,?)", (key,t))
                    self.counts[key] = self.counts.get(key, 0) + 1
                    self.cash_rounds.add(pair)
        if self.since is None:
            self.since = self.db.execute("SELECT min(first_seen) FROM rounds").fetchone()[0]
        recent = self.db.execute("""
            SELECT count(*),coalesce(sum(gaps>0 OR reconnects>0 OR delayed>0 OR pause>1.5 OR partial),0),coalesce(max(pause),0)
            FROM (SELECT * FROM rounds ORDER BY rowid DESC LIMIT 96)
        """).fetchone()
        return dict(since=self.since, samples=totals[0], gaps=totals[1], delayed=totals[2],
                    reconnects=totals[3], longest_pause=round(totals[4], 2), partial=bool(totals[5]),
                    recent_rounds=recent[0], affected=recent[1], recent_pause=round(recent[2],2))

    def skip_reason(self, account, ticker):
        pair = account.id, ticker
        if self.db and pair in self.cash_rounds:
            return "cash"
        if self.db and pair in self.changed_rounds:
            return "recheck"
        return "other"

    def annotate(self, accounts, rows):
        for account, row in zip(accounts, rows, strict=True):
            row["cash_skips"] = self.counts.get(account.id, 0) if self.db else None
            if getattr(account, "immediate", False):
                row["recheck_skips"] = self.changed.get(account.id, 0) if self.db else None
        return rows
