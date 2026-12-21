"""Predeclared search space and cash scenarios. Never look at a result here."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import hashlib
import json
import math
from pathlib import Path
import random

from ..lab_plan import ALL, RULES, STRESS, catalog

TRAIN, HOLD, FORWARD = 144, 48, 14 * 96
BUDGETS = (50, 100, 150, 250, 500, 600, 1000)
SIZES = (3, 7, 15)
FAMILIES = tuple(dict.fromkeys(r["family"] for r in catalog() if r["desk"]))
BASE = dict(slots=[["settle", 7]], cap=7, allocation=100)
JANUARY = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)


def encode(value):
    return json.dumps(value, sort_keys=True, default=str, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


# A changed protocol must not continue another protocol's trial.
VERSION = digest([RULES, [(p.name, p.read_text(encoding="utf8"))
                          for p in sorted(Path(__file__).parent.glob("*.py"))]])


def signal_group(key):
    spec = ALL[key].entry
    return spec.min_seconds_elapsed, spec.min_ask, spec.max_ask


def proposals(number):
    """Deduplicate equal-sized controls. Include both priorities and mixed entry bands."""
    rng = random.Random(number)
    for k in FAMILIES:
        for size in SIZES:
            yield dict(slots=[[k, size]], cap=max(size, 7), allocation=100)
    for count in (2, 3, 4):
        for i in range(32):
            keys = rng.sample(FAMILIES, count)
            if i % 2 == 0:
                # Deliberately include a complementary entry band, not just varied exits.
                other = [k for k in FAMILIES if k not in keys and
                         ALL[k].entry.min_ask != ALL[keys[0]].entry.min_ask]
                if other:
                    keys[-1] = rng.choice(other)
            cap = rng.choice([7, 15, 24])
            slots = [[k, rng.choice([s for s in SIZES if s <= cap])] for k in keys]
            allocation = rng.choice([80, 100])
            for ordered in (slots, slots[::-1]):
                yield dict(slots=ordered, cap=cap, allocation=allocation)


def protocol(number):
    alpha = .05 / (number * (number + 1))
    # Plan before seeing any outcomes. At least an all-wins sequence must
    # be capable of passing the shrinking per-study significance cutoff.
    days = max(FORWARD // 96, math.ceil(math.log2(2 / alpha)))
    return dict(version=VERSION, recipes={k: r.digest for k, r in ALL.items() if k not in STRESS},
                baseline=BASE, no_trade=0, budgets=BUDGETS, sizes=SIZES, seed=number,
                train=TRAIN, hold=HOLD, forward=days * 96, primary=100, stress_ms=1500,
                depth="0.5", check_ms=1250, normal_ms=250, alpha=alpha)


def wallet(plan, starting):
    available = D(starting) * plan["allocation"] / 100
    share = (available / len(plan["slots"])).quantize(D(".01"), rounding="ROUND_DOWN")
    return dict(slots=[share] * len(plan["slots"]), idle=D(starting) - share * len(plan["slots"]),
                flows=D(0), starting=starting, applied=[])


def cashflow(state, amount, label):
    """Between completed rounds only. Withdraw idle cash first. Never borrow."""
    if label in state["applied"] or label + " refused" in state["applied"]:
        return
    slots, idle = list(map(D, state["slots"])), D(state["idle"])
    if amount > 0:
        # Additional principal cannot silently raise the frozen risk limit.
        if label == "replenishment":
            restored = list(map(D, state["withdrawn"]))
            slots = [a + b for a, b in zip(slots, restored, strict=True)]
            amount_idle = amount - sum(restored)
            if amount_idle < 0:
                raise ValueError("Invalid withdrawal history")
            idle += amount_idle
        else:
            idle += amount
    else:
        need = -amount
        if need > idle + sum(slots):
            state["applied"].append(label + " refused")
            return
        need, idle = max(D(0), need - idle), max(D(0), idle - need)
        state["withdrawn"] = []
        for i in range(len(slots)):
            debit = min(slots[i], need)
            state["withdrawn"].append(debit)
            slots[i] -= debit
            need -= debit
    state.update(slots=slots, idle=idle, flows=D(state["flows"]) + amount)
    state["applied"].append(label)


def scenarios(plan, start, opened, prior):
    """Return independent desks. No unconfirmed proceeds or external balances."""
    desks = {}
    for name in [*map(str, BUDGETS), "benchmark", "stress", "deposit", "shortage"]:
        spec = BASE if name == "benchmark" else plan
        state = prior.get(name) or wallet(spec, int(name) if name.isdigit() else 100)
        if name == "deposit" and start <= JANUARY <= opened:
            cashflow(state, D(500), "Jan 1 PT hypothetical deposit")
        if name == "shortage":
            for days, amount, label in [(4, -75, "withdrawal"), (8, 75, "replenishment")]:
                if opened >= start + timedelta(days=days) and label + " refused" not in state["applied"]:
                    if days == 8 and "withdrawal" not in state["applied"]:
                        continue
                    cashflow(state, D(amount), label)
        desks[name] = spec, state
    return desks


def singles():
    for key in FAMILIES:
        for size in SIZES:
            spec = dict(slots=[[key, size]], cap=size + 1, allocation=100)
            yield f"{key}/{size}", (spec, wallet(spec, 100))
