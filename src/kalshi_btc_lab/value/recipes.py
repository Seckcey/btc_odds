"""The seventeen frozen rules. Changing one starts a different experiment, never an edited one."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal as D

from ..favorites.recipes import (BOOK_CLOCK_SKEW, CUSHION, DEADLINE, LATENCY_MS, MAX_BOOK_DELAY, MAX_BRTI_AGE, TIMEOUT_MS,
                                 VISIBLE, YES_ABOVE)
from .facts import Facts

# Raise this when the decision, sizing, fill or settlement code changes meaning.
VERSION = "value-v1"
START = D(2000)
# The account decides once a minute, when the minute ends.
MINUTES = range(1, 14)
# An order may pay one cent more than the price it saw, and never more than 99 cents.
SLACK, HIGHEST = D(".01"), D(".99")
# Smaller additions than this share of the account are not worth an order.
STEP = D(".004")
ZERO = D(0)


@dataclass(frozen=True)
class Recipe:
    key: str
    name: str
    share: D
    when: Callable[[Facts], bool]
    # Purchases in one game, and the minutes between two of them.
    buys: int = 1
    apart: int = 1
    # Shares of the account to hold in total, by the number of reasons.
    steps: tuple = ()

    def wants(self, facts):
        """The share of the account this recipe would spend at this minute, or hold in total if it builds up."""
        if not self.when(facts):
            return ZERO
        return self.steps[len(facts.reasons)] if self.steps else self.share


@dataclass(frozen=True)
class Bought:
    """One earlier purchase in the same game."""
    minute: int
    side: str
    share: D


def to_buy(recipe, wanted, minute, side, bought):
    """The share of the account to spend now. The live app uses the same function."""
    if not wanted or len(bought) >= recipe.buys:
        return ZERO
    if bought and (bought[0].side != side or minute - bought[-1].minute < recipe.apart):
        return ZERO
    if recipe.steps:
        more = wanted - sum(b.share for b in bought)
        return more if more >= STEP else ZERO
    return wanted


def ceiling(ask):
    """The most an order may pay for a contract."""
    return min(ask + SLACK, HIGHEST)


def _has(*names):
    return lambda f: f.value and set(names) <= set(f.reasons)


def _still(f):
    """The price has been good for two minutes, or it paused."""
    return "held" in f.reasons or "paused" in f.reasons


RECIPES = (
    Recipe("second_opinion", "Second opinion", D(".02"), lambda f: f.between(1, 9, "80", "98.5") and f.edge >= .01),
    Recipe("big_discount", "Big discount", D(".025"), lambda f: f.between(1, 8, "80", "98.5") and f.discount >= .07),
    Recipe("paused_price", "Paused price", D(".025"), _has("paused", "own_lead")),
    Recipe("cheap_and_paused", "Cheap and paused", D(".025"), lambda f: f.again and "paused" in f.reasons),
    Recipe("still_cheap", "Still cheap", D(".025"), lambda f: f.again and "own_lead" in f.reasons),
    Recipe("cautious_opinion", "Cautious opinion", D(".025"),
           lambda f: f.between(1, 9, "80", "98.5") and f.cautious >= .003),
    Recipe("four_reasons", "Four reasons", D(".03"), lambda f: f.value and len(f.reasons) >= 4),
    Recipe("five_reasons", "Five reasons", D(".03"), lambda f: f.value and len(f.reasons) >= 5),
    Recipe("build_up", "Build-up", D(".035"), lambda f: f.value and len(f.reasons) >= 2, buys=4,
           steps=(ZERO, ZERO, D(".0075"), D(".015"), D(".0225"), D(".03"), D(".035"))),
    Recipe("in_thirds", "In thirds", D(".01"), _has("own_lead"), buys=3, apart=2),
    Recipe("near_sure", "Near-sure, held", D(".03"),
           lambda f: f.between(3, 9, "90.1", "98.5") and f.edge >= 0 and {"held", "own_lead"} <= set(f.reasons)),
    Recipe("calm_leader", "Calm leader", D(".04"),
           lambda f: f.between(3, 9, "90.1", "98.5") and f.edge >= 0 and "calm" in f.checks),
    Recipe("yardstick", "Yardstick", D(".015"), lambda f: f.value),
    Recipe("eight_checks", "Eight checks", D(".04"), lambda f: f.between(3, 13, "80", "98.5") and len(f.checks) >= 6),
    Recipe("weekend_shift", "Weekend shift", D(".025"), lambda f: f.value and f.weekend and _still(f)),
    Recipe("off_guard", "Off guard", D(".025"), lambda f: _has("off_guard", "own_lead")(f) and _still(f)),
    Recipe("seventies", "Seventies", D(".01"), lambda f: f.between(1, 9, "70", "79.99")
           and (f.edge >= .015 or f.discount >= .06) and len(f.reasons) >= 3),
)
KEYS = {r.key: r for r in RECIPES}


def wishes(facts):
    """What every recipe wants of this leader. The live app works it out again before it believes a decision."""
    return {r.key: share for r in RECIPES if (share := r.wants(facts))}


def protocol():
    return dict(version=VERSION, start=str(START), minutes=[MINUTES[0], MINUTES[-1]],
                recipes=[[r.key, str(r.share), r.buys, r.apart, [str(s) for s in r.steps]] for r in RECIPES],
                slack=str(SLACK), highest=str(HIGHEST), step=str(STEP), strike_types=list(YES_ABOVE),
                max_brti_age_seconds=MAX_BRTI_AGE.total_seconds(), latency_ms=LATENCY_MS, timeout_ms=TIMEOUT_MS,
                max_book_delay_seconds=MAX_BOOK_DELAY, book_clock_skew_seconds=BOOK_CLOCK_SKEW, cushion=str(CUSHION),
                deadline_seconds=DEADLINE.total_seconds(), visible_seconds=VISIBLE.total_seconds())
