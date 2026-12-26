"""Read the desk's existing display snapshot. Never call the exchange or change desk state."""

import logging
import time

from .astra_recorder import Recorder
from .astra_rounds import round_summary
from .astra_watch import atomic_json, project, read


def snapshot(desk):
    # The order worker takes priority. Its RLock is released before all
    # calculations, reading prices or writing the monitor's own files.
    if not desk.lock.acquire(blocking=False):
        return None
    try:
        return desk.view()
    finally:
        desk.lock.release()


def write_update(directory, recorder, view, market, worker, now):
    if not market or not 0 <= now - (market.get("now") or 0) // 1000 < 5:
        market = {}
    # Watch should still receive order and worker status if the chart has
    # paused or if round accounting cannot be updated on this tick.
    frame = project(view,market,worker,now)
    try:
        previous, current = recorder.observe(view,market,now) if worker else (None,None)
        if current:
            frame["rounds"] = round_summary([previous,current] if previous else [current])
        atomic_json(directory / "rounds.json",
                    dict(at=now,history=[current] if current else [],archived=True))
    finally:
        atomic_json(directory / "desk.json",frame)


def publish(desk, root):
    directory = root / "in"
    recorder = None
    warned = False
    while True:
        try:
            if recorder is None:
                recorder = Recorder(directory)
            market = read(desk.feed.parent / "round.json")
            view = snapshot(desk)
            if view is not None:
                write_update(directory,recorder,view,market,desk.worker_ok(),int(time.time()))
                warned = False
        except Exception:
            # Never propagate a monitor failure to the order worker, nor log
            # order, balance or connection details. Watch ages out stale data.
            if not warned:
                logging.warning("Astra could not publish a complete desk update. Retrying.")
                warned = True
        time.sleep(1)
