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
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from .orderbook import OrderBookState
from .practice_health import PracticeHealth
from .quiet import Account, ORIGINAL, Quotes, RECIPES
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso, utc_now
from .walk_forward import _evaluate_spec_entry

LOG = logging.getLogger(__name__)
ACCOUNT_ERRORS = (ArithmeticError, ValueError, KeyError, sqlite3.Error, OSError)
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
        self.opened = parse_utc(market["open_time"])
        self.close = parse_utc(market["close_time"])
        self.complete = started_at is None or started_at <= self.opened
        self.observed_from = self.opened if self.complete else started_at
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
        self.last_frame = None
        self.snapshot_source = None
        self.invalidated = False
        self.interrupted = False
        self.arrivals = [a for a in accounts if getattr(a, "immediate", False)]
        self.failed = set()

    def invalidate(self, at=None, *, cancel=True):
        """Withdraw an unusable signal. A continuous price change can still precede arrival."""
        self.invalidated = True
        self.last = None
        self.interrupted = True
        self.quotes.mids.clear()
        for account in self.arrivals:
            account.checking = None
            if cancel and account.arrival and id(account) not in self.failed:
                self.interrupt_account(account, at or self.last_frame or self.last_sample or self.observed_from)

    def interrupt_account(self, account, at):
        try:
            account.interrupt(at)
        except ACCOUNT_ERRORS:
            self.fail_account(account)

    def caught_up(self, now):
        # Drain complete frames first. A price stamped at arrival can still
        # reach this worker within the 1.5-second acceptance window.
        through = now - timedelta(seconds=1.5)
        stamp = utc_iso(through)
        for account in self.accounts:
            if id(account) in self.failed or not account.broker.has_active_orders:
                continue
            try:
                if getattr(account, "immediate", False):
                    account.advance(through)
                else:
                    account.broker.expire_stale_orders(stamp)
            except ACCOUNT_ERRORS:
                self.fail_account(account)

    def fail_account(self, account):
        LOG.exception("Practice account unavailable for this round")
        account.state = "error"
        self.failed.add(id(account))

    def gap(self, at=None):
        self.connection = self.fee = None
        # Historical frames reconstruct the price ladder after a restart.
        # They must not add a second copy of old stats or trigger orders.
        if at is None or (self.last_frame is not None and at < self.last_frame):
            at = self.last_frame or self.opened
        if at >= self.observed_from:
            self.invalidate(at)
            self.gaps += 1

    def track_arrivals(self, ts, boundary):
        for account in self.arrivals:
            if not account.arrival or id(account) in self.failed:
                continue
            try:
                if boundary and (not self.fee or not self.fee.is_finite() or self.fee != account.broker.fee_multiplier):
                    account.interrupt(ts)
                elif not boundary and ts <= account.arrival[0]:
                    # A temporary cross inside a batch can clear before arrival.
                    account.arrival = (account.arrival[0], self.book.immutable_copy())
                else:
                    account.advance(ts, self.book)
            except ACCOUNT_ERRORS:
                self.fail_account(account)

    def consume(self, rec: dict, now: datetime) -> dict | None:
        stamp = rec["received_at_utc"]
        ts = parse_utc(stamp)
        # Only pre-close observations belong to this round. A closing status
        # or fee reset cannot change the outcome of a sale due before close.
        if ts and self.close <= ts <= now:
            return
        data = rec["ws_message"]
        msg, seq = data["msg"], data["seq"]
        identity = (rec["session_id"], data["sid"], rec["l2_clear_gen"])
        if (not ts or msg["market_ticker"] != self.book.ticker or type(seq) is not int
                or rec.get("ticker_active") is not True or rec.get("sid_seq_rejected")
                or rec.get("batch_post_degraded") or rec.get("eval_outcome") == "batch_interrupted"):
            self.gap(ts)
            return
        if ts > now or (self.last_frame is not None and ts < self.last_frame):
            self.gap(min(ts, now))
            return
        self.last_frame = ts
        if data["type"] == "orderbook_snapshot":
            if ts >= self.observed_from and self.snapshot_source is not None and identity != self.snapshot_source:
                self.reconnects += 1
                self.invalidate(ts)
            self.snapshot_source = identity
            self.connection, self.fee = identity, None
            self.book.apply_ws_snapshot(msg, seq=seq, received_at_utc=stamp, envelope=data)
        elif self.connection is None:
            return
        elif (identity != self.connection or data["type"] != "orderbook_delta"
              or seq != self.book.last_seq + 1
              or not self.book.apply_ws_delta(msg, seq=seq, received_at_utc=stamp, envelope=data)):
            self.gap(ts)
            return
        boundary = rec.get("batch_eval_boundary") is True
        if boundary and "eval_fee_confirmed" in rec:
            self.fee = Decimal(rec["eval_fee_multiplier"]) if rec["eval_fee_confirmed"] is True else None
        if ts < self.observed_from:
            return
        # Arrival is on the recorded timeline. A later continuous frame cannot
        # retroactively replace or invalidate the last price before arrival.
        self.track_arrivals(ts, boundary)
        if not boundary:
            return
        if not self.book.is_usable or self.book.crossed_book or not self.book.exchange_ts_ms:
            self.invalidate(ts, cancel=False)
            return
        lag = now.timestamp() - self.book.exchange_ts_ms / 1000
        if (now - ts).total_seconds() > 1.5 or not -0.25 <= lag <= 1.5:
            # A delayed but valid high bid can still rule out a later entry.
            # It cannot qualify a trade or count toward fresh observations.
            if lag >= -.25:
                self.quotes.remember_highs(self.book)
            self.delayed += 1
            self.invalidate(ts, cancel=False)
            return
        if self.last_sample and ts <= self.last_sample:
            self.invalidate(ts, cancel=False)
            return
        if not self.fee or not self.fee.is_finite() or not 0 < self.fee <= 10:
            self.invalidate(ts)
            return
        if now >= self.close:
            self.invalidate(now, cancel=False)
            return
        if self.interrupted:
            if (ts - (self.last_sample or self.observed_from)).total_seconds() >= 5:
                self.complete = False
            self.interrupted = False
        self.last = ts
        self.invalidated = False
        self.longest_pause = max(self.longest_pause, (ts - (self.last_sample or self.observed_from)).total_seconds())
        self.last_sample = ts
        self.samples += 1
        self.quotes.observe(self.book, ts)
        row = self.quotes.entry_row(self.book, ts, self.market, self.fee) if self.complete else None
        for account in self.accounts:
            if id(account) in self.failed:
                continue
            try:
                entry = row
                if getattr(account, "immediate", False) and (self.close - now).total_seconds() < ORIGINAL.min_seconds_to_close:
                    entry = None
                account.on_quote(self.market, self.book, ts, self.fee, entry)
            except ACCOUNT_ERRORS:
                # One ledger failure must not turn a valid price into a feed gap.
                self.fail_account(account)
                continue
            if not self.complete and account.state == "watching":
                account.state = "next_round"
        # Publish market data only. This service cannot see credentials or submit real orders.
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
        day = parse_utc(current.market["open_time"]).date()
        path = root / f"date={day}" / f"market={current.book.ticker}" / "orderbook_ws.jsonl"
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
                if not line:
                    current.caught_up(utc_now())
                return
            gaps = current.gaps
            record = None
            try:
                record = json.loads(line)
                quote = current.consume(record, utc_now())
            except (ValueError, KeyError, TypeError, InvalidOperation, OverflowError):
                current.gap(parse_utc(record.get("received_at_utc")) if isinstance(record, dict) else None)
                quote = None
            if current.gaps != gaps or current.invalidated:
                publish(dest, {"gap": True})
                current.invalidated = False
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


def mark_failed(account, current):
    if current is not None:
        current.fail_account(account)
    else:
        LOG.exception("Practice account unavailable between rounds")
        account.state = "error"


def rotate_accounts(accounts, now, current):
    # The new round owns any failure. Retry the failed account on the next
    # rotation without blocking another ledger or new price publication.
    stamp = utc_iso(now)
    for account in accounts:
        try:
            if getattr(account, "immediate", False):
                account.interrupt(now)
            else:
                account.broker.expire_stale_orders(stamp)
            account.state = "waiting"
        except ACCOUNT_ERRORS:
            mark_failed(account, current)


def settle_open(db, accounts, now, current=None):
    by_ticker = {}
    for account in accounts:
        if current and id(account) in current.failed:
            continue
        for eid, meta in account.broker.episode_meta.items():
            if meta["state"] == "open":
                by_ticker.setdefault(account.broker.episodes[eid].ticker, []).append(account)
    for ticker, holders in by_ticker.items():
        row = db.execute("SELECT ticker,status,close_time,settlement_ts,result FROM markets WHERE ticker=?", (ticker,)).fetchone()
        if row and parse_utc(row["close_time"]) <= now:
            for account in holders:
                if current and id(account) in current.failed:
                    continue
                try:
                    account.settle(dict(row), now)
                except ACCOUNT_ERRORS:
                    mark_failed(account, current)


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
                reporting = time.monotonic() >= refresh
                if reporting:
                    refresh = time.monotonic() + 2
                    market = current_market(db, now)
                    if not market or not current or market["ticker"] != current.book.ticker:
                        health.observe(current, now)
                        if current and now < current.close:
                            started_at = now
                        tape.close()
                        publish(OUTPUT / "prices/quote.json", {"gap": True})
                        current = Round(market, accounts, started_at=started_at) if market else None
                        rotate_accounts(accounts, now, current)
                    settle_open(db, accounts, now, current)
                if current:
                    tape.drain(current, INPUT / "raw", OUTPUT / "prices" / "quote.json")
                if reporting:
                    now = utc_now()
                    publish(OUTPUT / "results.json", {
                        "as_of": utc_iso(now), "mode": "practice",
                        "ticker": current.book.ticker if current else None,
                        "last_quote": utc_iso(current.last) if current and current.last else None,
                        "samples": current.samples if current else 0, "gaps": current.gaps if current else 0,
                        "quality": health.observe(current, now),
                        "accounts": health.annotate(accounts, [a.scoreboard() for a in accounts]),
                    })
                time.sleep(.035 if current else .5)
        finally:
            health.close()
            tape.close()
            db.close()
            store.close()


if __name__ == "__main__":
    run()
