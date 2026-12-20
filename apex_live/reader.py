"""Offline market reader. No private mount, login, network or paper broker."""

from decimal import Decimal
import fcntl
import sqlite3
import json
import logging
import math
from pathlib import Path
import time

from kalshi_btc_lab.quiet import Quotes
from kalshi_btc_lab.quiet_worker import INPUT, Round, Tape, current_market, open_reader, publish
from kalshi_btc_lab.time_utils import parse_utc, utc_now

OUT = Path("/market")


class LiveQuotes(Quotes):
    features = None

    def entry_row(self, *args):
        row = super().entry_row(*args)
        # The lower-price and alternative target screens also need observations
        # when the original trade did not qualify.
        self.features = {k: v for k, v in row.items() if k not in ("yes", "no")} if row else None
        return row


class LiveRound(Round):
    def __init__(self, market, started_at):
        super().__init__(market, [], started_at=started_at)
        self.quotes = LiveQuotes()
        # Treat opening as a gap until the first usable boundary arrives.
        # If opening peaks are unknown, this round can price exits but not entries.
        self.interrupted = True

    def consume(self, rec, now):
        # A boundary following a long interruption can skip entry_row entirely.
        self.quotes.features = None
        quote = super().consume(rec, now)
        if quote:
            quote.update(
                features=self.quotes.features if self.complete else None,
                price_ranges=self.market["price_ranges"],
            )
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
            for row in report["accounts"] + report.get("execution", []):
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
    return out


def run():
    started = utc_now()
    feed = OUT / "quote.json"
    publish(feed, {"gap": True})
    db = open_reader(INPUT)
    tape, current, refresh, summaries = Tape(), None, 0, 0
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
