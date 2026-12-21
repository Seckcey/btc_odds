"""Signed-in browser fixture for the analyst view. Loopback only, with mock providers and synthetic facts."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from test_analysts import ASTRA, CARBON, FABLE, OPUS, START, Lab, good, one_idea, signed_app

PORT = 8108
DAYS = 12


class Clock(Lab):
    """Runs simulated mornings first, then lets the same clock advance in real time."""
    live_from = None

    @property
    def now(self):
        return self.base + timedelta(seconds=time.monotonic() - self.live_from if self.live_from else 0)

    @now.setter
    def now(self, value):
        self.base = value


def simulate(folder, ready, stop):
    # SQLite connections stay on one thread, so the worker side lives entirely here.
    lab = Clock(folder, setattr, weekly_ideas=True)
    lab.respond = lambda model, task, sheet: good(sheet) if task == "daily_briefing" else one_idea(
        sheet, extra="time_of_day" if model == OPUS else "none")
    for model in (ASTRA, OPUS, FABLE):
        lab.switch(model, True)
    for day in range(DAYS):
        lab.morning(day, clean=91 - day)
        for _ in range(3):
            lab.engine.step()
        if day < DAYS - 1:
            # Older mornings are closed, so their accuracy counts. Only the last one waits for blind scores.
            lab.control.reveal(str((START + timedelta(days=day)).date()))
        if day == 9:
            lab.switch(CARBON, True)
    lab.live_from = time.monotonic()
    ready.lab = lab
    ready.set()
    while not stop.wait(1):
        lab.engine.step()
    lab.engine.close()


def main():
    with TemporaryDirectory() as folder:
        ready, stop = threading.Event(), threading.Event()
        worker = threading.Thread(target=simulate, args=(Path(folder), ready, stop), daemon=True)
        worker.start()
        if not ready.wait(60):
            raise SystemExit("The synthetic worker did not start")
        store, app = signed_app(ready.lab)
        try:
            with closing(store):
                print(f"Synthetic analysts ready on port {PORT}, last morning {(START + timedelta(days=DAYS - 1)).date()}", flush=True)
                app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=False)
        finally:
            stop.set()
            worker.join(5)


if __name__ == "__main__":
    main()
