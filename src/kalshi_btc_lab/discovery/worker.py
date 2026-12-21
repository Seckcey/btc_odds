"""Run one low-priority process. A stop or interruption rolls back only the current job."""
from contextlib import closing
import fcntl
import logging
import os
from pathlib import Path
import resource
import shutil
import time

from ..lab_plan import atomic, boundary
from ..time_utils import utc_iso, utc_now
from .brief import brief, quality
from .queue import LIMIT, advance, cohort, connect
from .source import pressure, Unusable

LOG = logging.getLogger(__name__)


class YieldWork(Exception):
    pass


class Worker:
    def __init__(self, home, root, db):
        self.home, self.root, self.db = home, root, db
        self.path = home / "report" / "brief.json"
        self.path.parent.mkdir(exist_ok=True)
        self.report = {}
        self.last = self.started = time.monotonic()
        self.boundary = None
        self.job_start = None

    def publish(self, state):
        usage = resource.getrusage(resource.RUSAGE_SELF)
        size = (self.home / "research.db").stat().st_size
        atomic(self.path, dict(self.report, at=utc_iso(), state=state, api_cost=0,
                               db_mb=round(size / 1e6, 2), peak_mb=round(usage.ru_maxrss / 1024, 1),
                               cpu_s=round(usage.ru_utime + usage.ru_stime, 2),
                               uptime_s=int(time.monotonic() - self.started)))

    def checkpoint(self, force=False):
        if not force and time.monotonic() - self.last < 5:
            return
        self.last = time.monotonic()
        now = utc_now()
        if (self.home / "research.db").stat().st_size >= LIMIT - 10_000_000 or shutil.disk_usage(self.home).free < 2**31:
            raise YieldWork("Storage limit · paused")
        if os.getloadavg()[0] >= 3.5:
            raise YieldWork("Yielding to other work")
        reason = pressure(self.root, self.home, now)
        if reason:
            raise YieldWork(reason)
        if self.job_start and self.last - self.job_start > 600:
            raise Unusable("Replay exceeded 10 minutes")
        if not force:
            self.publish("Replaying a closed round")

    def step(self):
        self.job_start = None
        self.checkpoint(True)
        now = utc_now()
        current = cohort(self.db, now)
        if self.boundary != boundary(now):
            self.report["quality"] = quality(self.root, now)
            self.boundary = boundary(now)
        if (self.report.get("research", {}).get("id") != current["id"] or
                self.report.get("period") != utc_iso(boundary(now))):
            self.report["research"] = brief(self.db, now)
            self.report["period"] = utc_iso(boundary(now))
        self.job_start = time.monotonic()
        worked = advance(self.db, self.root, now, self.checkpoint)
        if worked:
            self.report["research"] = brief(self.db, utc_now())
            self.report["last_seconds"] = round(time.monotonic() - self.job_start, 2)
        self.report["computed_at"] = utc_iso(now)
        self.publish("Processing" if worked else "Waiting for closed rounds")
        return 2 if worked else 25


def run(home=Path("/research"), root=Path("/input")):
    os.nice(15)
    with (home / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(connect(home)) as db:
            worker = Worker(home, root, db)
            worker.publish("Starting")
            while True:
                try:
                    delay = worker.step()
                except YieldWork as exc:
                    worker.publish(str(exc))
                    delay = 30
                except Exception as exc:
                    # Never emit data, paths or provider responses. Keep the queue intact.
                    LOG.error("Research paused (%s)", type(exc).__name__)
                    worker.report.pop("research", None)
                    worker.publish("Research unavailable · retrying")
                    delay = 30
                time.sleep(delay)


if __name__ == "__main__":
    run()
