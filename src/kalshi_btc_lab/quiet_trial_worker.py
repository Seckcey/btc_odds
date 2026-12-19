"""Read the saved price tape in a networkless container with its own account store."""

from __future__ import annotations

import fcntl
from pathlib import Path
import time

from .practice_health import PracticeHealth
from .quiet_trials import EXECUTION_TRIALS, TRIALS, TrialAccount, TrialQuotes, comparison
from .quiet_worker import INPUT, Round, Tape, current_market, open_reader, publish, settle_open
from .storage import OperationalStore
from .time_utils import utc_iso, utc_now

HOME = Path("/trials")


class TrialRound(Round):
    def __init__(self, market, accounts, *, started_at):
        super().__init__(market, accounts, started_at=started_at)
        self.quotes = TrialQuotes()

    def consume(self, rec, now):
        # Use the existing snapshot, sequence, freshness and fee checks. No price
        # or order signal from this group is published to the trading app.
        super().consume(rec, now)
        return None


def run():
    report = HOME / "report"
    report.mkdir(exist_ok=True)
    with (HOME / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = OperationalStore(HOME / "trials.sqlite3")
        execution_store = OperationalStore(HOME / "execution.sqlite3")
        health = PracticeHealth(HOME)
        db = open_reader(INPUT)
        tape = Tape()
        try:
            start = utc_now()
            originals = [TrialAccount(r, store, start) for r in TRIALS]
            execution = [TrialAccount(r, execution_store, start) for r in EXECUTION_TRIALS]
            accounts = originals + execution
            current, refresh = None, 0
            while True:
                if time.monotonic() >= refresh:
                    refresh = time.monotonic() + 2
                    now = utc_now()
                    for account in accounts:
                        account.broker.expire_stale_orders(utc_iso(now))
                    settle_open(db, accounts, now)
                    market = current_market(db, now)
                    if not market or not current or market["ticker"] != current.book.ticker:
                        health.observe(current, now)
                        tape.close()
                        current = TrialRound(market, accounts, started_at=start) if market else None
                        for account in accounts:
                            account.state = "waiting"
                    publish(report / "results.json", {
                        "mode": "practice", "as_of": utc_iso(now),
                        "ticker": current.book.ticker if current else None,
                        "last_quote": utc_iso(current.last) if current and current.last else None,
                        "samples": current.samples if current else 0,
                        "gaps": current.gaps if current else 0,
                        "quality": health.observe(current, now),
                        "accounts": health.annotate(originals, comparison(originals)),
                        "execution": health.annotate(execution, comparison(execution)),
                    })
                if current:
                    # Tape writes a gap marker only, to disposable container storage.
                    tape.drain(current, INPUT / "raw", Path("/tmp/gap.json"))
                time.sleep(.035 if current else .5)
        finally:
            tape.close()
            db.close()
            health.close()
            execution_store.close()
            store.close()


if __name__ == "__main__":
    run()
