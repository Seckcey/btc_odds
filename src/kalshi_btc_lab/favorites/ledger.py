"""One private SQLite file per experiment. A game and all of its entries are saved together or not at all."""
from __future__ import annotations

from decimal import Decimal as D
import json
import sqlite3

from ..time_utils import parse_utc, utc_iso
from .execution import payout
from .recipes import RECIPES, START
from .rules import EARLIER, RULES

# The triggers make saved evidence final. An open entry can be paid once, and nothing else can ever change.
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS games(
  ticker TEXT PRIMARY KEY, opened TEXT NOT NULL, closed TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('evaluated','unpriced','excluded')),
  reason TEXT, signal TEXT, recorded TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS games_opened ON games(opened,ticker);
CREATE TABLE IF NOT EXISTS entries(
  recipe TEXT NOT NULL, ticker TEXT NOT NULL REFERENCES games(ticker),
  state TEXT NOT NULL CHECK(state IN ('missed','open','settled')),
  reason TEXT, side TEXT NOT NULL, budget TEXT, limit_price TEXT, requested TEXT, quantity TEXT, cost TEXT,
  fees TEXT, fills TEXT, payout TEXT, settled TEXT, PRIMARY KEY(recipe,ticker));
CREATE INDEX IF NOT EXISTS entries_open ON entries(ticker) WHERE state='open';
CREATE TRIGGER IF NOT EXISTS meta_fixed BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS meta_kept BEFORE DELETE ON meta BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS games_fixed BEFORE UPDATE ON games BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS games_kept BEFORE DELETE ON games BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_fixed BEFORE UPDATE OF recipe,ticker,reason,side,budget,limit_price,requested,
  quantity,cost,fees,fills ON entries BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_paid_once BEFORE UPDATE ON entries
  WHEN OLD.state!='open' OR NEW.state!='settled' OR NEW.payout IS NULL OR NEW.settled IS NULL
  BEGIN SELECT RAISE(ABORT,'final'); END;
CREATE TRIGGER IF NOT EXISTS entries_kept BEFORE DELETE ON entries BEGIN SELECT RAISE(ABORT,'final'); END;
"""
FIELDS = ("recipe", "ticker", "state", "reason", "side", "budget", "limit_price", "requested", "quantity",
          "cost", "fees", "fills")


class RulesChanged(RuntimeError):
    """These wallets belong to other rules. Keep them, and start the new rules in a new folder."""


class Ledger:
    def __init__(self, path, mode, boundary, now):
        """`boundary` separates the experiments. The first value ever saved is the one that counts."""
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO meta VALUES(?,?)", dict(
                mode=mode, rules=RULES, boundary=utc_iso(boundary), created=utc_iso(now)).items())
        meta = {r["key"]: r["value"] for r in self.db.execute("SELECT key,value FROM meta")}
        if meta["mode"] != mode or meta["rules"] not in (RULES, *EARLIER):
            self.db.close()
            raise RulesChanged(f"{mode} ledger was created under other rules")
        self.mode, self.created = mode, meta["created"]
        self.boundary = parse_utc(meta["boundary"])
        # Balances are always the start plus recorded payouts minus recorded costs. Nothing else can move them.
        # A recipe that was taken out keeps its entries on file but has no wallet any more.
        self.cash = {r.key: START for r in RECIPES}
        for row in self.db.execute("SELECT recipe,cost,payout FROM entries WHERE state!='missed'"):
            if row["recipe"] in self.cash:
                self.cash[row["recipe"]] += D(row["payout"] or 0) - D(row["cost"])
        self.version = 0

    def close(self):
        self.db.close()

    def has(self, ticker):
        return self.db.execute("SELECT 1 FROM games WHERE ticker=?", (ticker,)).fetchone() is not None

    def last(self):
        """The position of the newest recorded game."""
        row = self.db.execute("SELECT opened,ticker FROM games ORDER BY opened DESC,ticker DESC LIMIT 1").fetchone()
        return (row["opened"][:19], row["ticker"]) if row else ("", "")

    def record(self, market, state, now, *, reason=None, signal=None, entries=()):
        cash = dict(self.cash)
        for e in entries:
            cash[e["recipe"]] -= D(e.get("cost") or 0)
            if cash[e["recipe"]] < 0:
                raise ArithmeticError("A paper wallet cannot borrow")
        rows = [tuple(dict(e, ticker=market["ticker"], fills=json.dumps(e.get("fills", []))).get(f) for f in FIELDS)
                for e in entries]
        with self.db:
            self.db.execute("INSERT INTO games VALUES(?,?,?,?,?,?,?)", (
                market["ticker"], _stamp(market["open_time"]), _stamp(market["close_time"]), state, reason,
                json.dumps(signal) if signal else None, utc_iso(now)))
            self.db.executemany(
                f"INSERT INTO entries({','.join(FIELDS)}) VALUES({','.join('?' for _ in FIELDS)})", rows)
        self.cash = cash
        self.version += 1

    def open_tickers(self):
        return [r[0] for r in self.db.execute("SELECT DISTINCT ticker FROM entries WHERE state='open' ORDER BY ticker")]

    def settle(self, ticker, result, at):
        """Pay every wallet that holds this game. The caller has already checked the official result."""
        held = [dict(r) for r in self.db.execute(
            "SELECT e.*,g.closed FROM entries e JOIN games g USING(ticker) WHERE e.state='open' AND ticker=?", (ticker,))]
        if any(at < parse_utc(e["closed"]) for e in held):
            raise ValueError("A game cannot pay before it closes")
        paid = {e["recipe"]: payout(e, result) for e in held}
        with self.db:
            for recipe, amount in paid.items():
                self.db.execute("UPDATE entries SET state='settled',payout=?,settled=? "
                                "WHERE recipe=? AND ticker=? AND state='open'", (str(amount), utc_iso(at), recipe, ticker))
        for recipe, amount in paid.items():
            if recipe in self.cash:
                self.cash[recipe] += amount
        self.version += bool(paid)

    def entries(self):
        """Every qualifying opportunity of the wallets above, oldest game first."""
        return [dict(r) for r in self.db.execute(
            "SELECT e.*,g.opened,g.closed,g.signal FROM entries e JOIN games g USING(ticker) ORDER BY g.opened,e.ticker")
                if r["recipe"] in self.cash]

    def tally(self):
        """Counts of games by state and reason."""
        return [tuple(r) for r in self.db.execute("SELECT state,reason,count(*) FROM games GROUP BY state,reason")]

    def span(self):
        return tuple(self.db.execute("SELECT min(opened),max(opened),count(DISTINCT opened) FROM games "
                                     "WHERE reason IS NOT 'schedule'").fetchone())


def _stamp(raw):
    at = parse_utc(raw)
    return utc_iso(at) if at else str(raw or "")
