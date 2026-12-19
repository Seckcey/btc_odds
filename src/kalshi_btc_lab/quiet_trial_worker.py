"""Read the saved price tape in a networkless container with its own account store."""

from __future__ import annotations

import fcntl
from pathlib import Path
import time

from .practice_health import PracticeHealth
from .quiet_trials import EXECUTION_TRIALS, TRIALS, TrialAccount, TrialQuotes, comparison
from .quiet_worker import INPUT, Round, Tape, current_market, open_reader, publish, rotate_accounts, settle_open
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

    def ready_to_rotate(self, tape, root, dest, now):
        """Drain prices stamped before close before settling the last sales."""
        close = self.close
        if now >= close and any(a.arrival for a in self.arrivals):
            tape.drain(self, root, dest)
            if any(a.arrival and id(a) not in self.failed for a in self.arrivals):
                # At EOF caught_up resolves each arrival 1.5s after it was due.
                # An incomplete final record eventually becomes unknown.
                return (now - close).total_seconds() >= 3
        return True


def run():
    report = HOME / "report"
    report.mkdir(exist_ok=True)
    with (HOME / "runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = OperationalStore(HOME / "trials.sqlite3")
        execution_store = OperationalStore(HOME / "execution_v2.sqlite3")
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
                reporting = time.monotonic() >= refresh
                if reporting:
                    refresh = time.monotonic() + 2
                    now = utc_now()
                    market = current_market(db, now)
                    if not market or not current or market["ticker"] != current.book.ticker:
                        if current and not current.ready_to_rotate(tape, INPUT / "raw", Path("/tmp/gap.json"), now):
                            refresh = 0
                            time.sleep(.035)
                            continue
                        health.observe(current, now)
                        if current and now < current.close:
                            start = now
                        tape.close()
                        current = TrialRound(market, accounts, started_at=start) if market else None
                        rotate_accounts(accounts, now, current)
                    settle_open(db, accounts, now, current)
                if current:
                    # Tape writes a gap marker only, to disposable container storage.
                    tape.drain(current, INPUT / "raw", Path("/tmp/gap.json"))
                if reporting:
                    now = utc_now()
                    ticker = current.book.ticker if current else None
                    quality = health.observe(current, now)
                    publish(report / "results.json", {
                        "mode": "practice", "as_of": utc_iso(now),
                        "ticker": ticker, "execution_version": 2,
                        "last_quote": utc_iso(current.last) if current and current.last else None,
                        "samples": current.samples if current else 0,
                        "gaps": current.gaps if current else 0,
                        "quality": quality,
                        "accounts": health.annotate(originals, comparison(originals, current_ticker=ticker, health=health)),
                        "execution": health.annotate(execution, comparison(execution, current_ticker=ticker, health=health)),
                    })
                time.sleep(.035 if current else .5)
        finally:
            tape.close()
            db.close()
            health.close()
            execution_store.close()
            store.close()


if __name__ == "__main__":
    run()
