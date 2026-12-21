"""Frozen forward-test settings and a one-way mailbox for the networkless practice lab."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from .quiet import RECIPES
from .quiet_trials import EXECUTION_TRIALS, TRIALS
from .time_utils import parse_utc, utc_iso, utc_now

ALL = {r.key: r for r in (*RECIPES, *TRIALS, *EXECUTION_TRIALS)}
STRESS = {"half", "slow"}


# Freeze the simulator as well as the source recipes. A restart must never
# reopen a different wallet or score one challenge under two sets of rules.
RULE_MODULES = (
    "lab_plan", "lab_accounts", "lab_worker", "lab_results", "quiet", "quiet_trials",
    "quiet_worker", "quiet_trial_worker", "walk_forward", "paper_broker", "economics",
    "features", "orderbook", "storage", "models", "time_utils", "coordinator",
    "practice_health", "replay", "fair_value", "analytics", "config",
)


def rules_digest():
    digest = hashlib.sha256(b"ioc-lab-v2")
    for recipe in ALL.values():
        digest.update(recipe.experiment_id.encode())
    for module in RULE_MODULES:
        digest.update(module.encode())
        digest.update(Path(__file__).with_name(module + ".py").read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


RULES = rules_digest()
RUN_ID = re.compile(r"[a-f0-9]{24}")
PERIOD = timedelta(minutes=15)


def boundary(now):
    return now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)


def money(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,7}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})", value) or D(value) <= 0:
        raise ValueError("Enter a positive dollar amount with at most two decimal places.")
    return format(D(value), ".2f")


def size(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("Each buy needs 1 to 100 whole contracts.")
    return value


def recipe(key):
    if not isinstance(key, str) or key not in ALL or key in STRESS:
        raise ValueError("Choose an available desk recipe.")
    return key


def family(r):
    """Which controls remain different once we standardize purchase size and timing?"""
    spec = r.entry
    return (spec.min_seconds_elapsed, spec.min_ask, spec.max_ask, r.hold, spec.target_roi,
            spec.loss_stop_net_roi, spec.max_hold_seconds, spec.close_buffer_seconds,
            r in RECIPES, r.key if r.key in STRESS else None)


def settings(data):
    if not isinstance(data, dict) or set(data) != {"budget", "size", "cap", "slots", "days", "baseline", "challenger"}:
        raise ValueError("Check the test fields and try again.")
    budget, quantity = money(data["budget"]), size(data["size"])
    cap = money(data["cap"]) if data["cap"] is not None else None
    if type(data["days"]) is not int or data["days"] not in (1, 7, 14, 30):
        raise ValueError("Choose a test length.")
    baseline, challenger = recipe(data["baseline"]), recipe(data["challenger"])
    if family(ALL[baseline]) == family(ALL[challenger]):
        raise ValueError("These recipes use the same rules at equal size. Pick a different challenger.")
    if not isinstance(data["slots"], list) or not 1 <= len(data["slots"]) <= 4:
        raise ValueError("Choose one to four practice slots.")
    slots = []
    for slot in data["slots"]:
        if not isinstance(slot, dict) or set(slot) != {"key", "cash", "size"}:
            raise ValueError("Check the slot settings.")
        slots.append(dict(key=recipe(slot["key"]), cash=money(slot["cash"]), size=size(slot["size"])))
    if sum(D(slot["cash"]) for slot in slots) > D(budget):
        raise ValueError("The slots share one wallet. Lower the slot amounts or increase the practice budget.")
    return dict(budget=budget, size=quantity, cap=cap, slots=slots, days=data["days"],
                baseline=baseline, challenger=challenger)


def catalog():
    items = []
    seen = {}
    for r in ALL.values():
        spec = r.entry
        items.append(dict(key=r.key, name=r.name, version=r.digest, group=getattr(r, "group", "first"),
                          family=seen.setdefault(family(r), r.key),
                          desk=r.key not in STRESS, hold=r.hold, minute=int(spec.min_seconds_elapsed // 60),
                          entry_goal=float(spec.target_roi * 100) if r.hold and spec.target_roi is not None else None,
                          entry_room=r.hold and spec.target_roi is not None,
                          goal=None if r.hold or spec.target_roi is None else int(spec.target_roi * 100),
                          loss=None if r.hold or spec.loss_stop_net_roi is None else int(-spec.loss_stop_net_roi * 100),
                          minutes=spec.max_hold_seconds // 60 if spec.close_buffer_seconds and not r.hold else None,
                          low=round(100 * spec.min_ask, 2), high=round(100 * spec.max_ask, 2)))
    return items


def freeze(data, now):
    plan = settings(data)
    start = boundary(now) + PERIOD
    if (start - now).total_seconds() < 10:
        start += PERIOD
    return dict(plan, id=secrets.token_hex(12), created=utc_iso(now), rules=RULES,
                start=utc_iso(start), end=utc_iso(start + timedelta(days=plan["days"])))


def atomic(path: Path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        try:
            tmp.write(json.dumps(data, default=str, allow_nan=False, separators=(",", ":")))
            tmp.flush()
            os.fsync(tmp.fileno())
        except Exception:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    os.replace(tmp.name, path)


def read(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def effective_end(plan, stop):
    end = parse_utc(plan["end"])
    return min(end, parse_utc(stop["end"])) if stop and stop["id"] == plan["id"] else end


def round_end(inbox, plan):
    # An accepted stop must be visible before the worker opens the next round.
    import fcntl
    with (inbox / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        return effective_end(plan, read(inbox / "finish.json"))


def request_test(inbox, report, data, now=None):
    # Timestamp after locking so a queued request cannot predate an open round.
    import fcntl
    with (inbox / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = now or utc_now()
        status = read(report / "status.json")
        if not status or status["rules"] != RULES or not -5 <= (now - parse_utc(status["at"])).total_seconds() < 45:
            raise RuntimeError("The practice lab is offline or updating. Try again shortly.")
        plan = read(inbox / "plan.json")
        if isinstance(data, dict) and "finish" in data:
            if not plan or data != {"finish":plan["id"]}:
                raise RuntimeError("That test is no longer active. Refresh the test list.")
            if plan["id"] == status["id"] and status["finished"]:
                raise RuntimeError("That test has already finished.")
            if boundary(now) + PERIOD >= parse_utc(plan["end"]):
                raise RuntimeError("This test is already in its last round or waiting for settlement.")
        if plan and (status["id"] != plan["id"] or not status["finished"]):
            if isinstance(data, dict) and "finish" in data:
                path = inbox / "finish.json"
                prior = read(path)
                if not prior or prior["id"] != plan["id"]:
                    atomic(path, dict(id=plan["id"], end=utc_iso(max(parse_utc(plan["start"]), boundary(now) + PERIOD))))
                return read(path)
            raise RuntimeError("A test is already running or queued. Open its results before starting another.")
        if status["id"] and (not plan or status["id"] != plan["id"]):
            raise RuntimeError("The lab is reconciling a prior run. Refresh before starting a new one.")
        plan = freeze(data, now)
        atomic(inbox / "plan.json", plan)
        return plan
