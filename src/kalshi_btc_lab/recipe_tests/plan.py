"""Settings, preview and mailbox for recipe tests. The website writes requests here. It never opens a wallet."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import hashlib
from pathlib import Path
import re

from ..economics import minimum_exit_grid_bid, net_buy_cost
from ..lab_plan import ALL, PERIOD, RULES as LAB_RULES, STRESS, atomic, boundary, read
from ..time_utils import parse_utc, utc_iso, utc_now

RECIPES = {key: r for key, r in ALL.items() if key not in STRESS}  # The 35 that Live can run.
RUN_ID = re.compile(r"[a-f0-9]{24}")
DAYS = (1, 7, 30)
MOST_SLOTS = 4
MOST_TESTS = 3
FRESH = timedelta(seconds=45)
AMOUNT = re.compile(r"[0-9]{1,7}(?:\.[0-9]{1,2})?")
OFFLINE = "Recipe tests are paused right now, so nothing was saved. Try again in a minute."


def rules_digest():
    """Everything that decides a buy, a sale or a balance. A test never continues under different rules."""
    digest = hashlib.sha256(b"recipe-tests-v1" + LAB_RULES.encode())
    for name in ("plan", "engine", "worker"):  # The worker decides when a game opens and when its result counts.
        digest.update(Path(__file__).with_name(name + ".py").read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


RULES = rules_digest()


class Refused(ValueError):
    """The settings need a change. The field name lets the form point at it."""

    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


class Busy(RuntimeError):
    """The settings are fine, but this cannot happen right now."""


def money(value, field):
    if not isinstance(value, str) or not AMOUNT.fullmatch(value) or D(value) <= 0:
        raise Refused("Enter dollars and cents, such as 100 or 6.50.", field)
    return format(D(value), ".2f")


def settings(data):
    if not isinstance(data, dict) or set(data) != {"slots", "cap", "days"} or not isinstance(data["slots"], list):
        raise Refused("Some settings are missing. Refresh the page and try again.")
    if not 1 <= len(data["slots"]) <= MOST_SLOTS:
        raise Refused("Choose one to four slots.", "count")
    slots = []
    for i, slot in enumerate(data["slots"], 1):
        if not isinstance(slot, dict) or set(slot) != {"key", "cash", "size"}:
            raise Refused("Some settings are missing. Refresh the page and try again.")
        if not isinstance(slot["key"], str) or slot["key"] not in RECIPES:
            raise Refused("Choose a recipe from the list.", f"key{i}")
        if type(slot["size"]) is not int or not 1 <= slot["size"] <= 100:
            raise Refused("Choose 1 to 100 whole contracts.", f"size{i}")
        slots.append(dict(key=slot["key"], cash=money(slot["cash"], f"cash{i}"), size=slot["size"]))
    cap = money(data["cap"], "cap") if data["cap"] is not None else None
    if type(data["days"]) is not int or data["days"] not in DAYS:
        raise Refused("Choose 1, 7 or 30 days.", "days")
    return dict(slots=slots, cap=cap, days=data["days"])


def cushion(size):
    """Live sets this aside for rounding before it sends an order. It is never charged."""
    return D(".01") + D(size) * D(".0001")


def room(spec, price, size):
    """The same check the recipe makes: can a later sale still reach its goal after fees?"""
    return spec.target_roi is None or minimum_exit_grid_bid(net_buy_cost(price, D(size)), D(size), target_roi=spec.target_roi) is not None


def preview(key, cash, size, cap):
    """What one full buy could cost, win and lose, using the exchange's fee formula."""
    spec = RECIPES[key].entry
    low, high = D(str(spec.min_ask)), D(str(spec.max_ask))
    price = D(".95") if low <= D(".95") <= high else high
    while price > low and not room(spec, price, size):  # Show a price this recipe would really buy at.
        price = max(low, price - D(".01"))
    tickets = price * size
    cost = net_buy_cost(price, D(size))
    need = cost + cushion(size)
    block = "goal" if not room(spec, price, size) else "cash" if need > D(cash) else "cap" if cap and need > D(cap) else None
    return dict(price=price, tickets=tickets, fee=cost - tickets, cost=cost, cushion=cushion(size), need=need,
                win=D(size) - cost, back=D(size), block=block, low=low, high=high)


def freeze(plan, key, now):
    start = boundary(now) + PERIOD
    if (start - now).total_seconds() < 10:
        start += PERIOD
    return dict(plan, id=key, created=utc_iso(now), rules=RULES, start=utc_iso(start),
                end=utc_iso(start + timedelta(days=plan["days"])))


def plans(inbox):
    """Every saved request, oldest first."""
    found = [read(path) for path in inbox.glob("*.json") if RUN_ID.fullmatch(path.stem)]
    return sorted((p for p in found if p), key=lambda p: (p["created"], p["id"]))


def final_end(inbox, plan):
    """The planned end, or the earlier one the owner asked for."""
    import fcntl

    # An accepted stop must be visible before the worker opens the next game.
    with (inbox / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        stop = read(inbox / f"{plan['id']}.stop")
    end = parse_utc(plan["end"])
    return min(end, parse_utc(stop["end"])) if stop else end


def gone(plan, stop, now):
    """A test past its last game never buys again. If its wallet can't be opened either, it holds no place."""
    return parse_utc((stop or plan)["end"]) <= now


def running(report, now):
    status = read(report / "status.json")
    if not status or status["rules"] != RULES or not timedelta(seconds=-5) <= now - parse_utc(status["at"]) < FRESH:
        raise Busy(OFFLINE)
    return status


def request_start(inbox, report, key, data, now=None):
    """Save one test. The form supplies the ID, so pressing Start twice cannot make two."""
    import fcntl

    if not isinstance(key, str) or not RUN_ID.fullmatch(key):
        raise Refused("Refresh the page and try again.")
    plan = settings(data)
    with (inbox / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = read(inbox / f"{key}.json")
        if saved:
            if any(saved[k] != v for k, v in plan.items()):
                raise Busy("This page already started a test, with other settings. Find it in My tests. To start another, open Test a recipe again.")
            return saved
        now = now or utc_now()  # Taken after the lock, so a queued request cannot join a game that already began.
        status = running(report, now)
        done, stuck = {t["id"] for t in status["tests"] if t["finished"]}, status.get("unopened", [])
        if sum(p["id"] not in done and not (p["id"] in stuck and gone(p, read(inbox / f"{p['id']}.stop"), now)) for p in plans(inbox)) >= MOST_TESTS:
            raise Busy("Three tests are already running. Stop one or wait for it to finish.")
        plan = freeze(plan, key, now)
        atomic(inbox / f"{key}.json", plan)
        return plan


def request_stop(inbox, report, key, now=None):
    """Finish after the current game. Open buys still wait for their results."""
    import fcntl

    if not isinstance(key, str) or not RUN_ID.fullmatch(key):
        raise Refused("This test is not on the list.")
    with (inbox / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan, path = read(inbox / f"{key}.json"), inbox / f"{key}.stop"
        if not plan:
            raise Refused("This test is not on the list.")
        saved = read(path)
        if saved:
            return saved
        now = now or utc_now()
        status = running(report, now)
        if any(t["id"] == key and t["finished"] for t in status["tests"]) or now >= parse_utc(plan["end"]):
            raise Busy("This test has already played its last game.")
        stop = dict(id=key, at=utc_iso(now), end=utc_iso(max(parse_utc(plan["start"]), min(parse_utc(plan["end"]), boundary(now) + PERIOD))))
        atomic(path, stop)
        return stop
