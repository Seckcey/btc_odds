"""A networkless practice observer. Only /maker is writable or holds our results."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
import fcntl
import json
import logging
from pathlib import Path
import sqlite3
import time

from .maker import RECIPES, WINDOW, compare, report, settled
from .maker_tape import TapeUnavailable
from .quiet_worker import TICKER, open_reader, publish
from .storage import normalized_terminal_market_result
from .time_utils import parse_utc, utc_iso, utc_now

LOG = logging.getLogger(__name__)
HOME = Path("/maker")
INPUT = Path("/input")


def initialize(home, now):
    (home / "report").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "maker.sqlite3")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS start(id INTEGER PRIMARY KEY, stamp TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO start VALUES(1,?)", (utc_iso(now),))
        db.execute("""CREATE TABLE IF NOT EXISTS pairs(
            recipe TEXT NOT NULL, ticker TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(recipe,ticker))""")
        db.execute("CREATE INDEX IF NOT EXISTS pair_state ON pairs(state)")
    return db


def trial_reader(root):
    path = root / "trials/trials.sqlite3"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    return db


def source_status(root, now):
    try:
        data = json.loads((root / "trials/report/results.json").read_bytes())
        ticker = data.get("ticker")
        if ticker and not TICKER.fullmatch(ticker):
            return None, "delayed"
        for key in ("as_of", "last_quote"):
            stamp = parse_utc(data.get(key))
            if not stamp or not -2 <= (now - stamp).total_seconds() < 30:
                return ticker, "delayed"
        return ticker, "ready" if ticker else "waiting"
    except (OSError, ValueError, AttributeError, TypeError):
        return None, "delayed"


def load_market(markets, ticker):
    row = markets.execute(
        "SELECT ticker,open_time,close_time,fee_multiplier,result,status,settlement_ts "
        "FROM markets WHERE ticker=?", (ticker,)).fetchone()
    return dict(row) if row else None


def saved(db, *states):
    """The recorded comparisons of the recipes that still take part."""
    keys = [r.key for r in RECIPES.values()]
    query = f"SELECT body FROM pairs WHERE recipe IN ({','.join('?' * len(keys))})"
    if states:
        query += f" AND state IN ({','.join('?' * len(states))})"
    return [row[0] for row in db.execute(query, (*keys, *states))]


def register(db, markets, orders, started, now, since_stamp):
    """Freeze the first buy decision, even if the originating paper order never filled."""
    since = parse_utc(started)
    decisions = orders.execute(
        "SELECT ticker,side,experiment_id,submitted_at_utc,limit_price FROM paper_orders "
        f"WHERE experiment_id IN ({','.join('?' * len(RECIPES))}) AND side_action='buy' AND submitted_at_utc>=? "
        "ORDER BY submitted_at_utc,intent_id", (*RECIPES, since_stamp)).fetchall()
    next_scan = utc_iso(now - timedelta(minutes=30))
    with db:
        for row in decisions:
            key, ticker = RECIPES[row["experiment_id"]].key, row["ticker"]
            if not TICKER.fullmatch(ticker or "") or db.execute(
                    "SELECT 1 FROM pairs WHERE recipe=? AND ticker=?", (key, ticker)).fetchone():
                continue
            at = parse_utc(row["submitted_at_utc"])
            if not at or not since <= at <= now:
                continue
            market = load_market(markets, ticker)
            if not market:
                next_scan = min(next_scan, utc_iso(at))
                continue  # Retry if the source databases are briefly out of sync.
            opened, close = parse_utc(market["open_time"]), parse_utc(market["close_time"])
            if opened and opened < since:
                continue  # Begin with the first full round after installation.
            signal = dict(key=key, ticker=ticker, side=row["side"], at=utc_iso(at),
                          limit_price=row["limit_price"], opened=market["open_time"],
                          close=market["close_time"], state="watching")
            if not opened or not close or not opened <= at < close or row["side"] not in ("yes", "no"):
                signal.update(state="excluded", reason="The original buying signal was incomplete.")
            db.execute("INSERT OR IGNORE INTO pairs VALUES(?,?,?,?)",
                       (key, ticker, signal["state"], json.dumps(signal)))
    return max(started, next_scan)


class Replay:
    """Only one reconstruction at a time. Keep reporting while a large tape is scanned."""
    def __init__(self, pool):
        self.pool = pool
        self.job = self.key = None

    def __call__(self, raw, pair):
        key = pair["key"], pair["ticker"]
        if self.job is None:
            self.key, self.job = key, self.pool.submit(compare, raw, pair.copy())
            return None
        if self.key != key or not self.job.done():
            return None
        job, self.job = self.job, None
        return job.result()

    def release_if_orphaned(self, pending):
        if self.job is not None and self.job.done() and self.key not in pending:
            self.job = None


def retry(pair, why, now, close):
    tries = pair.get("tries", 0) + 1
    LOG.warning("Practice comparison %s %s attempt %d: %s", pair["ticker"], pair["key"], tries, why)
    if now >= close + timedelta(seconds=30):
        pair.update(state="excluded", reason=why)
    else:
        delay = min(120, 5 * 2 ** min(tries - 1, 5))
        pair.update(tries=tries, reason=f"Checking again. {why}",
                    retry_at=utc_iso(min(close + timedelta(seconds=30), now + timedelta(seconds=delay))))


def advance(pair, market, raw, now, replay):
    """Price a signal only from its own time window. A later result cannot change the buys."""
    at, close = parse_utc(pair["at"]), parse_utc(pair["close"])
    if pair["state"] == "watching":
        if now < at + WINDOW + timedelta(seconds=3):
            return
        if pair.get("retry_at") and parse_utc(pair["retry_at"]) > now:
            return
        try:
            if not market or not market.get("fee_multiplier") or Decimal(str(market["fee_multiplier"])) != 1:
                raise TapeUnavailable("Unconfirmed fee terms")
            result = replay(raw, pair)
            if result is None:
                return
            pair.update(result, state="settling")
            pair.pop("retry_at", None)
        except TapeUnavailable as exc:
            retry(pair, str(exc), now, close)
            return
        except OSError:
            retry(pair, "Price file unavailable", now, close)
            return
    if pair["state"] == "settling" and now >= close:
        winner = normalized_terminal_market_result(market)
        stamp = parse_utc(market.get("settlement_ts")) if market else None
        if winner and stamp and close <= stamp <= now:
            settled(pair, pair["side"], winner)
            pair.update(state="settled", winner=winner)
        elif now >= close + timedelta(days=1):
            pair.update(state="excluded", reason="No confirmed round result after 24 hours.")


def tick(db, root, home, now, *, replay=compare, cache=None):
    if cache is None:
        cache = {}
    started = db.execute("SELECT stamp FROM start WHERE id=1").fetchone()[0]
    ticker, state = source_status(root, now)
    try:
        with closing(open_reader(root)) as markets, closing(trial_reader(root)) as orders:
            cache["since"] = register(db, markets, orders, started, now, cache.get("since", started))
            pending = saved(db, "watching", "settling")
            if isinstance(replay, Replay):
                replay.release_if_orphaned(set(db.execute("SELECT recipe,ticker FROM pairs WHERE state='watching'")))
            for body in pending:
                pair = json.loads(body)
                market = load_market(markets, pair["ticker"])
                try:
                    advance(pair, market, root / "raw", now, replay)
                except Exception as exc:
                    # A defect must be visible, isolated from other pairs and
                    # distinguishable from a normal market-data exclusion.
                    LOG.exception("Practice calculation failed for %s %s", pair["ticker"], pair["key"])
                    pair.update(state="excluded", reason="Calculation failed. Check the practice worker.",
                                error_type=type(exc).__name__)
                if json.dumps(pair) != body:
                    with db:
                        db.execute("UPDATE pairs SET state=?,body=? WHERE recipe=? AND ticker=?",
                                   (pair["state"], json.dumps(pair), pair["key"], pair["ticker"]))
    except (sqlite3.Error, OSError):
        state = "delayed"
        LOG.warning("Practice source unavailable. Retrying without discarding observations.")
    if cache.get("version") != db.total_changes:
        records = [json.loads(body) for body in saved(db)]
        cache["summary"] = report(records, started=started, now=now, ticker=ticker, state=state)
        cache["version"] = db.total_changes
    summary = cache["summary"]
    if state == "ready" and not summary["totals"]["signals"]:
        state = "waiting"
    publish(home / "report/results.json", dict(summary, state=state, ticker=ticker, as_of=utc_iso(now)))


def run():
    with (HOME / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(initialize(HOME, utc_now())) as db, ThreadPoolExecutor(max_workers=1) as pool:
            replay, cache = Replay(pool), {}
            while True:
                tick(db, INPUT, HOME, utc_now(), replay=replay, cache=cache)
                time.sleep(3)


if __name__ == "__main__":
    run()
