"""The frozen rules. Changing any value here starts a different experiment, never an edited one."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D

# Raise this when the decision, sizing, fill or settlement code changes meaning.
VERSION = "five-minute-favorites-v2"
# How many dollars Bitcoin must be away from the price to beat, and the shares of cash that are played then.
SHARES = {150: (5, 10), 250: (5, 10, 25, 50, 100), 300: (5, 10, 25, 50, 100)}
START = D(100)

ROUND = timedelta(minutes=15)
BEFORE_CLOSE = timedelta(seconds=300)
# BRTI ticks once a second. At a whole-second cutoff the newest tick we can know is normally 1 s old,
# or 2 s when delivery takes longer than a second.
MAX_BRTI_AGE = timedelta(seconds=3)
# The same delay and order lifetime as the lab's immediate-or-cancel practice orders.
LATENCY_MS = 250
TIMEOUT_MS = 1750
# How long an update may take from the exchange to the collector, as in the practice reader. This limits delivery,
# not age. A book that nobody changes stays valid for as long as the feed is shown to be running.
MAX_BOOK_DELAY = 1.5
BOOK_CLOCK_SKEW = .25
# A cent is held back, as in the lab, so rounding on many small fills stays inside the budget.
CUSHION = D(".01")
# Forward must decide this soon after the cutoff. In both experiments the update that proves the feed was running
# must have been received by then. Anything later is a miss, never a trade.
DEADLINE = timedelta(seconds=5)
# Frames stamped by an instant are on disk within this time.
VISIBLE = timedelta(seconds=1.5)

YES_ABOVE = ("greater", "greater_or_equal")

REASONS = {
    # The game cannot be judged.
    "schedule": "Not a standard 15-minute game",
    "unsettled": "No official result was recorded",
    "settlement_time": "Official result without a usable settlement time",
    "brti": "No fresh BRTI price known at the cutoff",
    "strike": "Price to beat not on record before the cutoff",
    "strike_type": "Above and below cannot be confirmed for this market",
    # The signal is known, but nobody can say what an order would have done.
    "offline": "The worker was not watching at the cutoff",
    "late": "The worker fell behind and missed the deadline",
    "book_missing": "No complete order book recording",
    "book_damaged": "The order book recording is damaged",
    "book_gap": "A break in the order book feed",
    "book_invalid": "The order book was crossed or incomplete",
    "book_stale": "An order book update arrived too late",
    "book_unconfirmed": "Nothing proves that the order book feed was still running",
    "fee_unconfirmed": "The fee was not confirmed",
    "fee_changed": "The fee changed before the order arrived",
    # The wallet or the market could not support a purchase.
    "budget_too_small": "The budget could not pay for one contract",
    "no_offers": "Less than one contract was offered",
    "no_fill": "The displayed offers were gone when the order arrived",
}


@dataclass(frozen=True)
class Recipe:
    gap: int
    percent: int

    @property
    def key(self):
        return f"gap{self.gap}_pct{self.percent}"

    @property
    def name(self):
        return f"${self.gap} gap · {self.percent}% of available cash"


RECIPES = tuple(Recipe(gap, percent) for gap, percents in SHARES.items() for percent in percents)
KEYS = {r.key: r for r in RECIPES}


def protocol():
    return dict(version=VERSION, start=str(START), recipes=[r.key for r in RECIPES],
                round_seconds=int(ROUND.total_seconds()), seconds_before_close=int(BEFORE_CLOSE.total_seconds()),
                strike_types=list(YES_ABOVE), max_brti_age_seconds=MAX_BRTI_AGE.total_seconds(),
                latency_ms=LATENCY_MS, timeout_ms=TIMEOUT_MS, max_book_delay_seconds=MAX_BOOK_DELAY,
                book_clock_skew_seconds=BOOK_CLOCK_SKEW, cushion=str(CUSHION),
                deadline_seconds=DEADLINE.total_seconds(), visible_seconds=VISIBLE.total_seconds())
