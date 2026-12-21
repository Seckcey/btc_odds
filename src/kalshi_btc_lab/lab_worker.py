"""Isolated forward tests. Writes only new test data, never the source accounts."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from datetime import timedelta
import fcntl
import logging
from pathlib import Path
import sqlite3
import time

from .lab_accounts import copies
from .lab_plan import PERIOD, RULES, RUN_ID, atomic, boundary, catalog, effective_end, read, round_end
from .lab_results import PENDING, old_totals, scores
from .quiet_trial_worker import TrialRound
from .quiet_worker import INPUT, Tape, current_market, open_reader, rotate_accounts, settle_open
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso, utc_now

HOME = Path("/lab")
LOG = logging.getLogger(__name__)


class Session:
    def __init__(self, home, plan, now):
        if not RUN_ID.fullmatch(plan["id"]):
            raise ValueError("Invalid test ID")
        self.home, self.plan = home, plan
        self.path = home / "report" / plan["id"]
        self.path.mkdir(exist_ok=True)
        self.store = None
        self.start = parse_utc(plan["start"])
        self.boot = now
        self.accounts = []
        self.tape = Tape()
        self.current = None
        self.output = self.path / "scores.json"
        self.prior = read(self.output)
        self.updated = self.prior["updated"] if self.prior else None
        self.finish = bool(self.prior and self.prior["finished"])
        self.obsolete = plan["rules"] != RULES
        if self.obsolete:
            # Never reopen an old broker with different rules. Keep its exact
            # archived evidence, marking any incomplete challenge interrupted.
            if self.prior and not self.finish:
                self.updated = utc_iso(now)
                atomic(self.output, dict(self.prior, finished=True, interrupted=True,
                                         actual_end=self.prior["through"], updated=self.updated))
            self.finish = True
            return
        if self.finish:
            return
        self.store = OperationalStore(home / (plan["id"] + ".sqlite3"))
        self.accounts = copies(plan, self.store, now)
        self.through = None
        self.events = {a.key: read(self.path / (a.key + ".json")) or {} for a in self.accounts}
        self.dirty = {a.key for a in self.accounts if not (self.path / (a.key + ".json")).exists()}
        for a in self.accounts:
            a.unconfirmed.update(t for t, e in self.events[a.key].items() if e.get("reason") == "unconfirmed_result")
        self.pending = {t for rows in self.events.values() for t, e in rows.items() if e["state"] in PENDING}
        # An interrupted publication must not turn a missing decision into a skip.
        self.recover = {ep.ticker for a in self.accounts for ep in a.broker.episodes.values()
                        if ep.ticker not in self.events[a.key]}
        atomic(self.path / "plan.json", plan)

    def close(self):
        self.tape.close()
        if self.store:
            self.store.close()

    def collect(self, ticker, close, previous=None, *, expired=False):
        self.pending.discard(ticker)
        self.recover.discard(ticker)
        for account in self.accounts:
            rows = self.events[account.key]
            saved = rows.get(ticker)
            if saved and saved["state"] not in PENDING:
                continue
            if not previous and not saved and f"{account.id}:{ticker}" not in account.broker.episodes:
                continue
            if saved and f"{account.id}:{ticker}" not in account.broker.episodes:
                rows[ticker] = dict(saved, state="unknown", unknown=True, gap=True, reason="missing_episode", net=None)
                self.dirty.add(account.key)
                continue
            event = account.event(ticker)
            if saved:
                gap = saved["gap"]
            else:
                gap = (previous is None or not previous.complete or not previous.samples or bool(previous.gaps)
                       or id(account) in previous.failed or previous.longest_pause >= 5
                       or not previous.last_sample or (close - previous.last_sample).total_seconds() >= 5)
            if expired and event["state"] in PENDING:
                account.expire(ticker)
                event.update(state="unknown", unknown=True, reason="unconfirmed_result", net=None)
            if event["state"] in PENDING:
                self.pending.add(ticker)
            result = dict(event, end=utc_iso(close), gap=gap)
            if result != saved:
                rows[ticker] = result
                self.dirty.add(account.key)

    def publish(self, through, finished, now, end):
        for key in self.dirty:
            atomic(self.path / (key + ".json"), self.events[key])
        self.dirty.clear()
        board = scores(self.events, self.plan, through)
        by_rule = {}
        groups = {}
        for a in self.accounts:
            if a.desk is None:
                groups[a.key] = by_rule.setdefault(a.family, a.key)
        atomic(self.output, dict(board, plan=self.plan, finished=finished, actual_end=utc_iso(end),
                                 updated=utc_iso(now), groups=groups, catalog=catalog()))
        self.through, self.finish, self.updated = through, finished, utc_iso(now)

    def step(self, markets, root, now):
        if self.finish:
            return
        end = round_end(self.home / "inbox", self.plan)
        through = min(end, max(self.start, boundary(now)))
        previous = self.current
        market = current_market(markets, now) if self.start <= now < end else None
        if market and not self.start <= parse_utc(market["open_time"]) < end:
            market = None
        changed = False
        if previous and previous.close <= now:
            if not previous.ready_to_rotate(self.tape, root / "raw", Path("/tmp/lab-gap.json"), now):
                return
            self.tape.close()
            self.current = None
            rotate_accounts(self.accounts, now, None)
            self.collect(previous.book.ticker, previous.close, previous)
            changed = True
        if market and not self.current:
            self.current = TrialRound(market, self.accounts, started_at=self.boot)
        settle_open(markets, self.accounts, now, self.current)
        for ticker in list(self.recover | self.pending):
            row = markets.execute("SELECT close_time FROM markets WHERE ticker=?", (ticker,)).fetchone()
            close = parse_utc(row[0]) if row else None
            if not close:
                # Recovery may outlive the market record. Our saved order
                # includes the contractual close even after a process crash.
                close = next((parse_utc(rows[ticker]["end"]) for rows in self.events.values()
                              if ticker in rows), None)
                close = close or next((parse_utc(o.market_close_utc) for a in self.accounts
                                       for o in a.broker.orders.values() if o.ticker == ticker and o.market_close_utc), end)
            if close > now:
                continue
            expired = now >= close + timedelta(days=1)
            if expired or ticker in self.recover or any(
                self.events[a.key].get(ticker, {}).get("state") in PENDING
                and a.broker.episode_meta.get(f"{a.id}:{ticker}", {}).get("state") != "open"
                for a in self.accounts
            ):
                self.collect(ticker, close, expired=expired)
                changed = True
        finished = (now >= end or end <= self.start) and not self.pending and not self.recover and not self.current
        if changed or finished or self.through != through or getattr(self, "scheduled_end", None) != end:
            self.publish_while_reading(root, through, finished, now, end)
            self.scheduled_end = end

    def publish_while_reading(self, root, through, finished, now, end):
        if not self.current:
            self.publish(through, finished, now, end)
            return
        # Only the main thread touches brokers, SQLite and the price tape.
        # Published rows contain detached values from completed rounds. Wait
        # before the next collect/status so a failed write cannot look complete.
        with ThreadPoolExecutor(max_workers=1) as writer:
            job = writer.submit(self.publish, through, finished, now, end)
            while not wait([job], timeout=.035).done:
                self.drain(root)
            job.result()

    def drain(self, root):
        if self.current:
            self.tape.drain(self.current, root / "raw", Path("/tmp/lab-gap.json"))

    def status(self):
        ticker = self.current.book.ticker if self.current else None
        return dict(id=self.plan["id"], finished=self.finish, ticker=ticker, updated=self.updated,
                    can_finish=not self.finish and boundary(utc_now()) + PERIOD < parse_utc(self.plan["end"]),
                    quote=utc_iso(self.current.last) if self.current and self.current.last else None,
                    stopping=effective_end(self.plan, read(self.home / "inbox/finish.json")) < parse_utc(self.plan["end"]),
                    current={a.key: dict(cash=str(a.broker.available_cash_usd), reserve=str(a.broker.reserved_cash_usd),
                                         event=a.event(ticker) if ticker else None,
                                         state=a.state, open=sum(m["state"] == "open" for m in a.broker.episode_meta.values())
                                         - len(a.unconfirmed))
                             for a in self.accounts})


def publish_recent(root, report):
    # Open and close the read-only connection entirely on the reporting thread.
    try:
        with closing(open_reader(root)) as reader:
            atomic(report / "recent.json", old_totals(root, reader, utc_now()))
    except (OSError, sqlite3.Error):
        LOG.warning("Original practice results temporarily unavailable.")


def run(home=HOME, root=INPUT):
    report = home / "report"
    report.mkdir(exist_ok=True)
    (home / "inbox").mkdir(exist_ok=True)
    session = None
    with ExitStack() as stack:
        lock = stack.enter_context((home / "worker.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        markets = open_reader(root)
        stack.callback(markets.close)
        history = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        scan = None
        old_at = next_update = 0
        runs = [read(d / "plan.json") for d in report.iterdir()
                if d.is_dir() and RUN_ID.fullmatch(d.name) and (d / "scores.json").is_file()]
        try:
            while True:
                if time.monotonic() >= next_update:
                    next_update = time.monotonic() + 2
                    try:
                        plan = read(home / "inbox/plan.json")
                    except OSError:
                        LOG.warning("Cannot read test mailbox. Keeping current test.")
                        plan = None
                    if plan and (not session or plan["id"] != session.plan["id"]):
                        if session and not session.finish:
                            raise RuntimeError("Cannot replace an active test")
                        if session:
                            session.close()
                            session = None
                        session = Session(home, plan, utc_now())
                    if session:
                        session.step(markets, root, utc_now())
                        if session.current and session.current.close <= utc_now():
                            next_update = 0
                            time.sleep(.035)
                            continue
                        if session.output.is_file() and session.plan not in runs:
                            runs.append(session.plan)
                    state = session.status() if session else dict(id=None, finished=True)
                    atomic(report / "status.json", dict(state, at=utc_iso(), rules=RULES,
                           runs=sorted(runs, key=lambda x: x["created"], reverse=True), catalog=catalog()))
                    if scan is not None and scan.done():
                        scan.result()
                        scan = None
                    if scan is None and time.monotonic() >= old_at:
                        old_at = time.monotonic() + 60
                        scan = history.submit(publish_recent, root, report)
                if session:
                    session.drain(root)
                time.sleep(.035 if session and session.current else .25)
        finally:
            if session:
                session.close()


if __name__ == "__main__":
    run()
