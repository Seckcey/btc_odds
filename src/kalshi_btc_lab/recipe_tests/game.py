"""What the site shows for the game being played now: target, Bitcoin price, and what Up and Down cost."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal as D
import json
import logging
import math
import sqlite3

from ..lab_plan import PERIOD
from ..quiet_worker import TICKER, current_market, open_reader, publish
from ..start_reader import retrying
from ..time_utils import parse_utc, utc_iso

LOG = logging.getLogger(__name__)
SKEW = 4000  # The index clock and ours may differ by this many milliseconds.
OVERLAP = 10_000  # Read a little further back each time, in case a price was saved late.
open_reader = retrying(open_reader)  # What the pages show gets past SQLite's false alarm too. See start_reader.py.


def recorder_file(root):
    """Which file the recorder's database is right now, or None while it is missing."""
    try:
        found = (root / "state/kalshi_lab.sqlite3").stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


def positive(value):
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def good(quote, now):
    """Live's freshness rule without its fee rule. A new file is not enough, because the reader also writes gap markers."""
    if not quote or quote.get("gap"):
        return False
    stamp, start, end = (parse_utc(quote.get(k)) for k in ("stamp", "open", "close"))
    return bool(
        TICKER.fullmatch(quote["ticker"]) and stamp and start and end and start <= stamp <= now < end and end - start == PERIOD
        and (now - stamp).total_seconds() <= 1.5 and -.25 <= now.timestamp() - quote["exchange_ms"] / 1000 <= 1.5)


def costs(quote):
    """The lowest price someone will sell each side for, in cents. Blank when nobody is selling."""
    found = {}
    for side, other in (("yes", "no"), ("no", "yes")):
        bids = quote["bids"][other]
        found[side] = float((1 - max(D(str(price)) for price, _ in bids)) * 100) if bids else None
    return found


class Board:
    """Publishes one small file a second from its own thread, so a slow read here never delays a recipe test."""

    def __init__(self, root, out):
        self.root, self.out = root, out
        self.db = self.market = self.quote = None
        self.points = {}
        self.price = None
        self.broken = False
        self.opened = None

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def _read(self, now):
        now_file = recorder_file(self.root)
        if self.db is not None and now_file != self.opened:
            self.close()
        if self.db is None:
            self.db, self.opened = open_reader(self.root), now_file
        market = current_market(self.db, now)
        if not market or not self.market or market["ticker"] != self.market["ticker"]:
            # Let go of the old game completely. Reopening also lets the recorder's file be replaced.
            self.points, self.price, self.quote = {}, None, None
            self.close()
            self.db, self.opened = open_reader(self.root), now_file
        self.market = market
        if not market:
            return None
        opened, stamp = int(parse_utc(market["open_time"]).timestamp() * 1000), int(now.timestamp() * 1000)
        strike = self.db.execute("SELECT floor_strike_text,strike_type FROM markets WHERE ticker=?", (market["ticker"],)).fetchone()
        since = max(opened, max(self.points, default=opened) - OVERLAP)
        for ts, received, value, average, size in self.db.execute(
            "SELECT source_ts_ms,received_at_utc,value,avg_60s_value,avg_60s_window_size FROM brti_observations "
            "WHERE index_id='BRTI' AND channel='cfbenchmarks_value' AND source_ts_ms BETWEEN ? AND ? ORDER BY source_ts_ms",
            (since, stamp),
        ):
            at, number = parse_utc(received), positive(value)
            if not number or not at or at > now or abs(at.timestamp() * 1000 - ts) > SKEW:
                continue
            self.points[ts] = round(number, 2)
            seen = min(int(at.timestamp() * 1000), ts)
            if self.price is None or seen >= self.price["at"]:
                self.price = dict(at=seen, value=round(number, 2), average=positive(average) if size == 60 else None)
        return dict(ticker=market["ticker"], open=opened, close=int(parse_utc(market["close_time"]).timestamp() * 1000),
                    target=positive(strike[0]) if strike else None)

    def _quote(self, now):
        try:
            quote = json.loads((self.root / "quiet/prices/quote.json").read_bytes())
            if self.market and quote.get("ticker") == self.market["ticker"] and good(quote, now):
                self.quote = dict(at=int(parse_utc(quote["stamp"]).timestamp() * 1000), **costs(quote))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            pass  # Keep the last good price. Its own time shows how old it is.

    def look(self, now):
        market = recorder = None
        try:
            market = self._read(now)
            row = self.db.execute("SELECT max(received_at_utc) FROM (SELECT received_at_utc FROM brti_observations ORDER BY id DESC LIMIT 5)").fetchone()
            recorder = row[0] if row else None
            if self.broken:
                LOG.info("The recorder's data can be read again.")
            self.broken = False
        except (OSError, sqlite3.Error):
            if not self.broken:
                LOG.warning("The recorder's data is unavailable. Trying again every second.")
            self.broken = True
            try:
                self.close()
            except sqlite3.Error:
                self.db = None
            # The clock still knows whether this game is over.
            if self.market and now < parse_utc(self.market["close_time"]):
                market = dict(ticker=self.market["ticker"], open=int(parse_utc(self.market["open_time"]).timestamp() * 1000),
                              close=int(parse_utc(self.market["close_time"]).timestamp() * 1000), target=None)
            else:
                self.points, self.price, self.quote, self.market = {}, None, None, None
        self._quote(now)
        return dict(at=utc_iso(now), market=market, points=sorted(self.points.items()), price=self.price, quote=self.quote,
                    recorder=dict(ok=not self.broken, last=recorder))

    def publish(self, now):
        publish(self.out / "game.json", self.look(now))


def original(root):
    """The first practice account's own trades, straight from the recorder. Newest first."""
    with closing(open_reader(root)) as db:
        rows = db.execute(
            "SELECT p.ticker,side,state,opened_at_utc,closed_at_utc,committed_cash_usd,realized_net_proceeds_usd,total_fees_usd,"
            "open_quantity,exit_reason,m.close_time FROM paper_episodes p LEFT JOIN markets m ON m.ticker=p.ticker "
            "WHERE experiment_id='exp_004_brti_fair_value_settlement_hold' ORDER BY opened_at_utc DESC").fetchall()
    trades = []
    net = D(0)
    for row in rows:
        cost, back = D(row["committed_cash_usd"]), D(row["realized_net_proceeds_usd"])
        if not cost and row["state"] != "open":
            continue  # An order that never filled.
        closed = row["state"] == "closed"
        net += back - cost if closed else 0
        trades.append(dict(ticker=row["ticker"], side=row["side"], at=row["opened_at_utc"], end=row["close_time"] or row["closed_at_utc"],
                           cost=str(cost), received=str(back), fees=row["total_fees_usd"], net=str(back - cost) if closed else None,
                           reason=row["exit_reason"]))
    done = [t for t in trades if t["net"] is not None]
    return dict(net=str(net), trades=len(done), wins=sum(D(t["net"]) > 0 for t in done), last=trades[0]["at"] if trades else None,
                recent=trades[:200])
