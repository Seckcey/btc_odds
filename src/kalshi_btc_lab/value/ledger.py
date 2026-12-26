"""One private SQLite file with the wallets of the seventeen recipes. A decision is saved before anybody hears of it."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from decimal import Decimal as D
import json
import sqlite3

from ..favorites.execution import payout
from ..favorites.ledger import RulesChanged
from ..favorites.recipes import ROUND
from ..time_utils import parse_utc, utc_iso
from .facts import Earlier, Facts
from .recipes import RECIPES, START, ZERO, Bought
from .rules import EARLIER, RULES

# The triggers make saved evidence final. A minute can be finished once, when its orders are through. An open purchase can
# be paid once. Nothing else can ever change.
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS minutes(
  ticker TEXT NOT NULL, minute INTEGER NOT NULL, opened TEXT NOT NULL, reason TEXT, facts TEXT, recorded TEXT NOT NULL,
  finished TEXT, PRIMARY KEY(ticker,minute), CHECK(reason IS NOT NULL OR facts IS NOT NULL));
CREATE INDEX IF NOT EXISTS minutes_opened ON minutes(opened);
CREATE TABLE IF NOT EXISTS entries(
  recipe TEXT NOT NULL, ticker TEXT NOT NULL, minute INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('missed','open','settled')),
  reason TEXT, side TEXT NOT NULL, share TEXT NOT NULL, budget TEXT, limit_price TEXT, requested TEXT, quantity TEXT,
  cost TEXT, fees TEXT, fills TEXT, payout TEXT, settled TEXT,
  PRIMARY KEY(recipe,ticker,minute), FOREIGN KEY(ticker,minute) REFERENCES minutes(ticker,minute));
CREATE INDEX IF NOT EXISTS entries_open ON entries(ticker) WHERE state='open';
CREATE TRIGGER IF NOT EXISTS meta_fixed BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS meta_kept BEFORE DELETE ON meta BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS minutes_fixed BEFORE UPDATE OF ticker,minute,opened,reason,facts,recorded ON minutes
  BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS minutes_finished_once BEFORE UPDATE ON minutes
  WHEN OLD.finished IS NOT NULL OR NEW.finished IS NULL BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS minutes_kept BEFORE DELETE ON minutes BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_fixed BEFORE UPDATE OF recipe,ticker,minute,reason,side,share,budget,limit_price,
  requested,quantity,cost,fees,fills ON entries BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_paid_once BEFORE UPDATE ON entries
  WHEN OLD.state!='open' OR NEW.state!='settled' OR NEW.payout IS NULL OR NEW.settled IS NULL
  BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_kept BEFORE DELETE ON entries BEGIN SELECT RAISE(ABORT,'final'); END;
"""
FIELDS = ("recipe", "ticker", "minute", "state", "reason", "side", "share", "budget", "limit_price", "requested",
          "quantity", "cost", "fees", "fills")
# How many games back the facts look.
MEMORY = 16


class Ledger:
    def __init__(self, path, boundary, now):
        """`boundary` is the first game that counts. The first value ever saved is the one that stays."""
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO meta VALUES(?,?)", dict(
                rules=RULES, boundary=utc_iso(boundary), created=utc_iso(now)).items())
        meta = {r["key"]: r["value"] for r in self.db.execute("SELECT key,value FROM meta")}
        if meta["rules"] not in (RULES, *EARLIER):
            self.db.close()
            raise RulesChanged("The value ledger was created under other rules")
        self.created, self.boundary = meta["created"], parse_utc(meta["boundary"])
        # Balances are always the start plus recorded payouts minus recorded costs. Nothing else can move them.
        self.cash = {r.key: START for r in RECIPES}
        self.held = {r.key: ZERO for r in RECIPES}
        for row in self.db.execute("SELECT recipe,state,cost,payout FROM entries WHERE state!='missed'"):
            if row["recipe"] in self.cash:
                self.cash[row["recipe"]] += D(row["payout"] or 0) - D(row["cost"])
                self.held[row["recipe"]] += D(row["cost"]) if row["state"] == "open" else ZERO
        # Counted along, because the table of minutes grows without end: games seen, and minutes by what was missing.
        self.games, self.latest = self.db.execute("SELECT count(DISTINCT opened),max(opened) FROM minutes").fetchone()
        self.minutes = Counter(dict(self.db.execute("SELECT reason,count(*) FROM minutes GROUP BY reason").fetchall()))
        self.version = 0

    def close(self):
        self.db.close()

    def worth(self, recipe):
        """Cash plus open positions at what they cost."""
        return self.cash[recipe] + self.held[recipe]

    @contextmanager
    def _buying(self, ticker, minute, entries):
        """One transaction that ends with these purchases. The balances change only once all of it is saved."""
        cash, held = dict(self.cash), dict(self.held)
        for e in entries:
            cost = D(e.get("cost") or 0)
            cash[e["recipe"]] -= cost
            held[e["recipe"]] += cost
            if cash[e["recipe"]] < 0:
                raise ArithmeticError("A paper wallet cannot borrow")
        rows = [tuple(dict(e, ticker=ticker, minute=minute, fills=json.dumps(e.get("fills", []))).get(f) for f in FIELDS)
                for e in entries]
        with self.db:
            yield
            self.db.executemany(
                f"INSERT INTO entries({','.join(FIELDS)}) VALUES({','.join('?' for _ in FIELDS)})", rows)
        self.cash, self.held = cash, held
        self.version += bool(entries)

    def record(self, ticker, opened, minute, now, *, reason=None, facts=None, entries=()):
        """Save what was decided for a minute, for good. With `entries=None` its orders are still on their way."""
        with self._buying(ticker, minute, entries or ()):
            self.db.execute("INSERT INTO minutes VALUES(?,?,?,?,?,?,?)", (
                ticker, minute, utc_iso(opened), reason, facts.text() if facts else None, utc_iso(now),
                None if entries is None else utc_iso(now)))
        self.games += utc_iso(opened) != self.latest
        self.latest = utc_iso(opened)
        self.minutes[reason] += 1

    def finish(self, ticker, minute, now, entries):
        """Save what became of a minute's orders, all of them together."""
        with self._buying(ticker, minute, entries):
            self.db.execute("UPDATE minutes SET finished=? WHERE ticker=? AND minute=?", (utc_iso(now), ticker, minute))

    def unfinished(self):
        """The decisions whose orders were still on their way when the program stopped."""
        return [(r["ticker"], r["minute"], Facts.load(json.loads(r["facts"]))) for r in self.db.execute(
            "SELECT ticker,minute,facts FROM minutes WHERE finished IS NULL ORDER BY opened,minute").fetchall()]

    def last_minute(self, ticker):
        return self.db.execute("SELECT max(minute) FROM minutes WHERE ticker=?", (ticker,)).fetchone()[0] or 0

    def past(self, ticker):
        """The facts of this game's earlier minutes."""
        return {r["minute"]: Facts.load(json.loads(r["facts"])) for r in self.db.execute(
            "SELECT minute,facts FROM minutes WHERE ticker=? AND facts IS NOT NULL ORDER BY minute", (ticker,))}

    def earlier(self, opened):
        """The games just before this one, by the second they opened."""
        found = {}
        for row in self.db.execute(
                "SELECT opened,minute,facts FROM minutes WHERE opened>=? AND opened<? AND facts IS NOT NULL",
                (utc_iso(opened - MEMORY * ROUND), utc_iso(opened))):
            facts = Facts.load(json.loads(row["facts"]))
            found.setdefault(int(parse_utc(row["opened"]).timestamp()), {})[row["minute"]] = facts
        return {start: Earlier(next(iter(minutes.values())).strike, minutes.get(5), minutes.get(8))
                for start, minutes in found.items()}

    def bought(self, recipe, ticker):
        return [Bought(r["minute"], r["side"], D(r["share"])) for r in self.db.execute(
            "SELECT minute,side,share FROM entries WHERE recipe=? AND ticker=? AND state!='missed' ORDER BY minute",
            (recipe, ticker))]

    def open_tickers(self):
        return [r[0] for r in self.db.execute("SELECT DISTINCT ticker FROM entries WHERE state='open' ORDER BY ticker")]

    def settle(self, ticker, result, at):
        """Pay every wallet that holds this game. The caller has already checked the official result."""
        rows = [dict(r) for r in self.db.execute(
            "SELECT e.*,m.opened FROM entries e JOIN minutes m USING(ticker,minute) "
            "WHERE e.state='open' AND ticker=?", (ticker,))]
        if any(at < parse_utc(e["opened"]) + ROUND for e in rows):
            raise ValueError("A game cannot pay before it closes")
        paid = [(e, payout(e, result)) for e in rows]
        with self.db:
            self.db.executemany("UPDATE entries SET state='settled',payout=?,settled=? "
                                "WHERE recipe=? AND ticker=? AND minute=? AND state='open'",
                                [(str(amount), utc_iso(at), e["recipe"], ticker, e["minute"]) for e, amount in paid])
        for e, amount in paid:
            if e["recipe"] in self.cash:
                self.cash[e["recipe"]] += amount
                self.held[e["recipe"]] -= D(e["cost"])
        self.version += bool(paid)

    def entries(self):
        """Every purchase and every try, oldest first."""
        return [dict(r) for r in self.db.execute(
            "SELECT e.*,m.opened,m.facts FROM entries e JOIN minutes m USING(ticker,minute) "
            "ORDER BY m.opened,e.ticker,e.minute")]
