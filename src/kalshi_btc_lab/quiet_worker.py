"""Tail the collector's committed WS run in a networkless companion container."""

from __future__ import annotations

import fcntl
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .orderbook import OrderBookState
from .practice_health import PracticeHealth
from .quiet import Account, ORIGINAL, Quotes, RECIPES
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso, utc_now
from .walk_forward import _evaluate_spec_entry

LOG = logging.getLogger(__name__)
INPUT = Path("/input")
OUTPUT = Path("/quiet")
TICKER = re.compile(r"KXBTC15M-[A-Z0-9]+-[0-9]{2}")


def publish(path: Path, obj: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, default=str, allow_nan=False), encoding="utf-8")
    os.replace(tmp, path)


class Round:
    def __init__(self, market: dict, accounts: list[Account], *, started_at: datetime | None = None):
        self.market = market
        # After a restart we can still sell, but we may have missed the earlier high bid.
        self.complete = started_at is None or started_at <= parse_utc(market["open_time"])
        self.observed_from = parse_utc(market["open_time"]) if self.complete else started_at
        self.accounts = accounts
        self.book = OrderBookState(market["ticker"])
        self.quotes = Quotes()
        self.connection = None
        self.fee = None
        self.last = None
        self.gaps = 0
        self.samples = 0
        self.delayed = self.reconnects = 0
        self.longest_pause = 0.0
        self.last_sample = None
        self.snapshot_source = None
        self.last_published = None

    def gap(self):
        self.connection = self.fee = self.last = None
        self.quotes.mids.clear()
        self.last_published = None
        self.gaps += 1

    def consume(self, rec: dict, now: datetime) -> dict | None:
        data = rec["ws_message"]
        msg, seq, stamp = data["msg"], data["seq"], rec["received_at_utc"]
        ts = parse_utc(stamp)
        identity = (rec["session_id"], data["sid"], rec["l2_clear_gen"])
        if (not ts or msg["market_ticker"] != self.book.ticker or type(seq) is not int
                or rec.get("ticker_active") is not True or rec.get("sid_seq_rejected")
                or rec.get("batch_post_degraded") or rec.get("eval_outcome") == "batch_interrupted"):
            self.gap()
            return
        if data["type"] == "orderbook_snapshot":
            if self.snapshot_source is not None and identity != self.snapshot_source:
                self.reconnects += 1
            self.snapshot_source = identity
            self.connection, self.fee = identity, None
            self.book.apply_ws_snapshot(msg, seq=seq, received_at_utc=stamp, envelope=data)
        elif self.connection is None:
            return
        elif (identity != self.connection or data["type"] != "orderbook_delta"
              or seq != self.book.last_seq + 1
              or not self.book.apply_ws_delta(msg, seq=seq, received_at_utc=stamp, envelope=data)):
            self.gap()
            return
        if rec.get("batch_eval_boundary") is not True:
            return
        if "eval_fee_confirmed" in rec:
            self.fee = Decimal(rec["eval_fee_multiplier"]) if rec["eval_fee_confirmed"] is True else None
        if not self.book.is_usable or self.book.crossed_book or not self.book.exchange_ts_ms:
            return
        if not 0 <= (now - ts).total_seconds() <= 1.5 or not -0.25 <= now.timestamp() - self.book.exchange_ts_ms / 1000 <= 1.5:
            if ts >= self.observed_from:
                self.delayed += 1
            return
        if self.last and ts <= self.last:
            return
        if not self.fee or not self.fee.is_finite() or not 0 < self.fee <= 10:
            return
        if not parse_utc(self.market["open_time"]) <= ts < parse_utc(self.market["close_time"]):
            return
        self.last = ts
        self.longest_pause = max(self.longest_pause, (ts - (self.last_sample or self.observed_from)).total_seconds())
        self.last_sample = ts
        self.samples += 1
        self.quotes.observe(self.book, ts)
        row = self.quotes.entry_row(self.book, ts, self.market, self.fee) if self.complete else None
        for account in self.accounts:
            account.on_quote(self.market, self.book, ts, self.fee, row)
            if not self.complete and account.state == "watching":
                account.state = "next_round"
        # Publish market data only. This service cannot see credentials or submit real orders.
        if self.last_published and (ts - self.last_published).total_seconds() < .1:
            return
        self.last_published = ts
        candidate = _evaluate_spec_entry(ORIGINAL, row) if row else None
        return {
            "ticker": self.book.ticker, "open": self.market["open_time"], "close": self.market["close_time"],
            "stamp": stamp, "exchange_ms": self.book.exchange_ts_ms, "fee": str(self.fee),
            "entry": {"side": candidate[0], "limit": str(candidate[1])} if candidate else None,
            "features": {k: v for k, v in row.items() if k not in ("yes", "no")} if candidate else None,
            "bids": {s: self.book.bids_descending(s) for s in ("yes", "no")},
        }


class Tape:
    """An incomplete last line is retried. A missing sequence requires another snapshot."""

    def __init__(self):
        self.handle = None
        self.path = None

    def close(self):
        if self.handle:
            self.handle.close()
        self.handle = self.path = None

    def drain(self, current: Round, root: Path, dest: Path):
        path = root / f"date={utc_now().date()}" / f"market={current.book.ticker}" / "orderbook_ws.jsonl"
        try:
            stat = path.stat()
        except FileNotFoundError:
            if self.handle:
                self.close()
                current.gap()
                publish(dest, {"gap": True})
            return
        if self.path != path or os.fstat(self.handle.fileno()).st_ino != stat.st_ino or stat.st_size < self.handle.tell():
            if self.handle:
                current.gap()
                publish(dest, {"gap": True})
            self.close()
            self.handle = path.open("rb")
            self.path = path
        for _ in range(4096):
            pos = self.handle.tell()
            line = self.handle.readline()
            if not line.endswith(b"\n"):
                self.handle.seek(pos)
                return
            gaps = current.gaps
            try:
                quote = current.consume(json.loads(line), utc_now())
            except (ValueError, KeyError, TypeError, InvalidOperation, OverflowError):
                current.gap()
                quote = None
            if current.gaps != gaps:
                publish(dest, {"gap": True})
            elif quote:
                publish(dest, quote)


def open_reader(root: Path):
    db = sqlite3.connect((root / "state/kalshi_lab.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    return db


def current_market(db: sqlite3.Connection, now: datetime) -> dict | None:
    stamp = utc_iso(now).split(".")[0] + "Z"
    row = db.execute(
        "SELECT m.ticker,open_time,close_time,price_ranges_json FROM markets m "
        "JOIN observed_markets o ON o.ticker=m.ticker WHERE open_time<=? AND close_time>? "
        "AND m.status='active' ORDER BY open_time DESC LIMIT 1", (stamp, stamp),
    ).fetchone()
    if row and TICKER.fullmatch(row["ticker"]) and row["price_ranges_json"]:
        return {**row, "price_ranges": json.loads(row["price_ranges_json"])}


def settle_open(db, accounts, now):
    tickers = {b.episodes[e].ticker for a in accounts for b in [a.broker]
               for e, m in b.episode_meta.items() if m["state"] == "open"}
    for ticker in tickers:
        row = db.execute("SELECT ticker,status,close_time,settlement_ts,result FROM markets WHERE ticker=?", (ticker,)).fetchone()
        if row and parse_utc(row["close_time"]) <= now:
            for a in accounts:
                a.settle(dict(row), now)


def run():
    logging.basicConfig(level=logging.INFO)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "prices").mkdir(exist_ok=True)
    with (OUTPUT / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = OperationalStore(OUTPUT / "practice.sqlite3")
        health = PracticeHealth(OUTPUT)
        now = utc_now()
        started_at = now
        publish(OUTPUT / "prices/quote.json", {"gap": True})
        accounts = [Account(r, store, now) for r in RECIPES]
        db = open_reader(INPUT)
        tape, current, refresh = Tape(), None, 0
        try:
            while True:
                now = utc_now()
                if time.monotonic() >= refresh:
                    refresh = time.monotonic() + 2
                    for a in accounts:
                        a.broker.expire_stale_orders(utc_iso(now))
                    settle_open(db, accounts, now)
                    market = current_market(db, now)
                    if not market or not current or market["ticker"] != current.book.ticker:
                        health.observe(current, now)
                        tape.close()
                        publish(OUTPUT / "prices/quote.json", {"gap": True})
                        current = Round(market, accounts, started_at=started_at) if market else None
                        for a in accounts:
                            a.state = "waiting"
                    publish(OUTPUT / "results.json", {
                        "as_of": utc_iso(now), "mode": "practice",
                        "ticker": current.book.ticker if current else None,
                        "last_quote": utc_iso(current.last) if current and current.last else None,
                        "samples": current.samples if current else 0, "gaps": current.gaps if current else 0,
                        "quality": health.observe(current, now),
                        "accounts": health.annotate(accounts, [a.scoreboard() for a in accounts]),
                    })
                if current:
                    tape.drain(current, INPUT / "raw", OUTPUT / "prices" / "quote.json")
                time.sleep(.035 if current else .5)
        finally:
            health.close()
            tape.close()
            db.close()
            store.close()


if __name__ == "__main__":
    run()
