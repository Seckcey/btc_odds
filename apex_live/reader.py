"""Offline market reader. No private mount, login, network or paper broker."""

from decimal import Decimal
import fcntl
import sqlite3
import json
import logging
import math
from pathlib import Path
import time

from kalshi_btc_lab.favorites.recipes import BEFORE_CLOSE, DEADLINE, YES_ABOVE
from kalshi_btc_lab.favorites.source import choose, recent_ticks, strike_value
from kalshi_btc_lab.quiet import Quotes
from kalshi_btc_lab.quiet_worker import INPUT, Round, Tape, current_market, open_reader, publish
from kalshi_btc_lab.start_reader import retrying
from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now
from kalshi_btc_lab.value.report import seal

OUT = Path("/market")


class LiveQuotes(Quotes):
    features = None

    def entry_row(self, *args):
        row = super().entry_row(*args)
        # Two recipes also buy where a 3% gain is out of reach, so they need these
        # when the other two would not buy.
        self.features = {k: v for k, v in row.items() if k not in ("yes", "no")} if row else None
        return row


# All of what Paper writes about one minute.
DECISION = ("rules", "at", "told", "ticker", "open", "close", "kind", "minute", "reason", "facts", "limit", "wants", "seal")


class Decisions:
    """What Paper last decided about the cheap leaders. Paper replaces this file a moment after each minute ends."""

    def __init__(self, path):
        self.path, self.stamp, self.told = path, None, None

    def newest(self):
        """The decision that stands in the file right now, or None if nobody can read one there. Nothing here may stop the reader."""
        try:
            info = self.path.stat()
            stamp = info.st_mtime_ns, info.st_ino, info.st_size
            if stamp != self.stamp:
                told = json.loads(self.path.read_bytes())
                json.dumps(told, allow_nan=False)  # The feed refuses such a number, and the other recipes need the feed.
                if told["seal"] != seal(told):
                    raise ValueError("Not what Paper wrote")
                self.told, self.stamp = told, stamp
        except (OSError, ValueError, LookupError, TypeError, RecursionError):
            self.told = self.stamp = None
        return self.told


class LiveRound(Round):
    def __init__(self, market, started_at):
        super().__init__(market, [], started_at=started_at)
        self.quotes = LiveQuotes()
        # Treat opening as a gap until the first usable boundary arrives.
        # If opening peaks are unknown, this round can price exits but not entries.
        self.interrupted = True
        self.cutoff = self.close - BEFORE_CLOSE
        self.strike = self.five = self.quote = self.told = self.value = None

    def learn(self, db, clock=utc_now):
        """Keep the price to beat while it still counts. One first seen after the cutoff never does, as on Paper."""
        row = db.execute(
            "SELECT floor_strike_text, strike_type FROM markets WHERE ticker=?", (self.book.ticker,)
        ).fetchone()
        if row and clock() <= self.cutoff:
            self.strike = strike_value(row[0]), row[1]

    def decide(self, root, now):
        """Find Bitcoin's price with five minutes left, from what had arrived by then. True once, when it is known.

        Nothing here may stop the reader. The other recipes need its prices to sell.
        """
        if self.five or not self.cutoff < now <= self.cutoff + DEADLINE:
            return False
        try:
            # Prices are saved in order. A sound one from after the cutoff proves that no earlier one is still on its
            # way. Without that proof the round is skipped. A later save could change the side.
            if not any(t.received > self.cutoff for t in recent_ticks(root, now)):
                return False
            tick = choose(recent_ticks(root, self.cutoff), self.cutoff)
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            return False
        found = dict(cutoff=utc_iso(self.cutoff))
        strike, kind = self.strike or (None, None)
        if not tick:
            found["reason"] = "brti"
        elif strike is None or kind not in YES_ABOVE:
            found["reason"] = "strike"
        else:
            found.update(price=str(tick.price), strike=str(strike), kind=kind)
        self.five = found
        if self.quote:
            self.quote["five"] = found
        return True

    def hear(self, told):
        """Pass on what Paper decided for the minute that just ended. True once whenever that changes.

        A decision that is gone, damaged or about another round takes the last one back. The desk checks what stands in it.
        """
        if told is self.told:
            return False
        self.told, found = told, None
        try:
            if told["ticker"] == self.book.ticker:
                found = {k: told[k] for k in DECISION}
        except (KeyError, TypeError):
            pass
        if found == self.value:
            return False
        self.value = found
        if self.quote:
            self.quote["value"] = found
        return True

    def gap(self, at=None):
        self.quote = None
        super().gap(at)

    def invalidate(self, *args, **kwargs):
        self.quote = None
        super().invalidate(*args, **kwargs)

    def consume(self, rec, now):
        # A boundary following a long interruption can skip entry_row entirely.
        self.quotes.features = None
        quote = super().consume(rec, now)
        if quote:
            quote.update(
                features=self.quotes.features if self.complete else None,
                price_ranges=self.market["price_ranges"],
                five=self.five,
                value=self.value,
            )
            # The desk has this one until the book changes. The Bitcoin price or a decision can arrive in between.
            self.quote = quote
        return quote


def positive(value):
    try:
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    except (ValueError, TypeError):
        pass


def snapshot(db, current, now):
    stamp = int(now.timestamp() * 1000)
    if not current or not current.opened <= now < current.close:
        return {"now": stamp, "market": None}
    ticker = current.book.ticker
    opened = int(current.opened.timestamp() * 1000)
    strike = db.execute(
        "SELECT floor_strike_text, strike_type FROM markets WHERE ticker=?", (ticker,)
    ).fetchone()
    market = dict(
        ticker=ticker,
        open=opened,
        close=int(current.close.timestamp() * 1000),
        target=positive(strike[0]) if strike else None,
        strike_type=strike[1] if strike else None,
    )
    points, price, asks = [], None, None
    for ts, received, value, avg, size in db.execute(
        "SELECT source_ts_ms,received_at_utc,value,avg_60s_value,avg_60s_window_size "
        "FROM brti_observations WHERE index_id='BRTI' AND channel='cfbenchmarks_value' "
        "AND source_ts_ms BETWEEN ? AND ? ORDER BY source_ts_ms",
        (opened, stamp),
    ):
        at = parse_utc(received)
        number = positive(value)
        if not number or not at or at > now or abs(at.timestamp() * 1000 - ts) > 4000:
            continue
        points.append([ts, number])
        as_of = min(int(at.timestamp() * 1000), ts)
        price = (
            dict(at=as_of, value=number, average=positive(avg) if size == 60 else None)
            if stamp - as_of <= 4000
            else None
        )
    if current.last and current.book.exchange_ts_ms and not current.book.crossed_book:
        at = min(current.book.exchange_ts_ms, int(current.last.timestamp() * 1000))
        if at >= opened and 0 <= stamp - at <= 3000:
            asks = {"at": at}
            for side in ("yes", "no"):
                levels = current.book.asks_ascending(side)
                asks[side] = float(levels[0][0] * 100) if levels else None
    return dict(now=stamp, market=market, points=points, price=price, asks=asks)


def scores(root):
    out = {}
    for name in ("quiet/results.json", "comparisons/results.json"):
        try:
            report = json.loads((root / name).read_bytes())
            if report["mode"] != "practice":
                continue
            for row in report["accounts"]:
                out[row["key"]] = dict(
                    as_of=report["as_of"],
                    start=str(Decimal(row["start"])),
                    net=str(Decimal(row["net"])),
                    wins=int(row["wins"]),
                    trades=int(row["trades"]),
                    days=int(row["days"]),
                )
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            logging.warning("Practice results temporarily unavailable")
    for name in ("favorites/forward.json", "value/results.json"):
        try:
            report = json.loads((root / name).read_bytes())
            if report["mode"] != "forward":
                continue
            for row in report["recipes"]:
                out[row["key"]] = dict(
                    as_of=report["at"],
                    start=str(Decimal(row["start"])),
                    net=str(Decimal(row["net"])),
                    wins=int(row["wins"]),
                    trades=int(row["settled"]),
                    days=max(0, (parse_utc(report["at"]) - parse_utc(report["boundary"])).days) + 1,
                )
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            logging.warning("Practice results temporarily unavailable")
    return out


def run():
    started = utc_now()
    feed = OUT / "quote.json"
    publish(feed, {"gap": True})
    # If the recorder saves just as this asks, SQLite can wrongly call the database read-only. Then ask again, for up to 0.1
    # seconds. Letting go of the prices at once would leave Live without any until the recorder's next full order book.
    db = retrying(open_reader)(INPUT)
    tape, current, refresh, summaries = Tape(), None, 0, 0
    paper = Decisions(INPUT / "value/now.json")
    while True:
        now = utc_now()
        reporting = time.monotonic() >= refresh
        if reporting:
            refresh = time.monotonic() + 1
            try:
                market = current_market(db, now)
            except sqlite3.OperationalError:
                publish(feed, {"gap": True})
                if current:
                    current.gap(now)
                time.sleep(0.2)
                refresh = 0
                continue
            if not market or not current or current.market != market:
                if current and now < current.close:
                    started = now
                tape.close()
                publish(feed, {"gap": True})
                current = LiveRound(market, started) if market else None
            if current:
                try:
                    current.learn(db)
                except sqlite3.OperationalError:
                    logging.warning("Price to beat temporarily unavailable")
        if current:
            news = current.decide(INPUT, utc_now()), current.hear(paper.newest())
            if any(news) and current.quote:
                publish(feed, current.quote)
            tape.drain(current, INPUT / "raw", feed)
        if reporting:
            try:
                publish(OUT / "round.json", snapshot(db, current, utc_now()))
            except sqlite3.OperationalError:
                logging.warning("Chart temporarily unavailable")
            if time.monotonic() >= summaries:
                publish(OUT / "scores.json", scores(INPUT))
                summaries = time.monotonic() + 10
        time.sleep(0.04)


if __name__ == "__main__":
    with (OUT / "reader.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run()
