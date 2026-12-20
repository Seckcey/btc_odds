"""Read the desk's existing display snapshot. Never call the exchange or change desk state."""

import logging
import time

from .astra_recorder import Recorder
from .astra_rounds import round_summary
from .astra_watch import atomic_json, project, read, read_policy


def snapshot(desk):
    # The order worker takes priority. Its RLock is released before all
    # calculations, reading prices or writing the monitor's own files.
    if not desk.lock.acquire(blocking=False):
        return None
    try:
        return desk.view()
    finally:
        desk.lock.release()


def write_update(directory, recorder, policy, view, market, worker, now):
    if not market or not 0 <= now - (market.get("now") or 0) // 1000 < 5:
        market = {}
    # Watch should still receive order and worker status if the chart has
    # paused or if round accounting cannot be updated on this tick.
    frame = project(view,market,worker,now,started=policy["started"],
                    watched=policy["slots"],expected_cap=policy["cap"])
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
    recorder = policy = None
    warned = False
    while True:
        try:
            if policy is None:
                policy = read_policy(root / "config/watch.json")
            if recorder is None:
                recorder = Recorder(directory)
            now = int(time.time())
            view = snapshot(desk)
            if view is not None:
                market = read(desk.feed.parent / "round.json")
                write_update(directory,recorder,policy,view,market,desk.worker_ok(),now)
                warned = False
        except Exception:
            # Never propagate a monitor failure to the order worker, nor log
            # order, balance or connection details. Watch ages out stale data.
            if not warned:
                logging.warning("Astra could not publish a complete desk update. Retrying.")
                warned = True
        time.sleep(1)
