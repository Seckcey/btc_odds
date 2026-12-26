"""What the Bitcoin index alone says about a game: how far the price can still move, and so how likely the leader wins.

Every number was learned once, from the Bitcoin prices of April to July 2026. None of them changes while the recipes
run, and no Kalshi price was used to learn them.
"""
from __future__ import annotations

from datetime import datetime
import math
from statistics import NormalDist
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
NORMAL = NormalDist()
# Seconds between the two prices of one step, and how long a missing second may repeat the last price.
STEP = FILL = 5
# At least this part of a window must be on record.
KNOWN = .8
# How much the last 5, 15, 60 and 240 minutes count in the forecast.
WINDOWS = {5: .21762, 15: .23482, 60: .25654, 240: .23107}
CONSTANT, HORIZON = -.028575, .152927
# The forecast was learned from one-minute candles. Five-second steps of the index measure this much more.
CANDLES = 1.16
# For each minute, how much wider than the forecast the moves were, and the degrees of freedom of their fat tails.
TAILS = {1: (1.4, 4), 2: (1.35, 5), 3: (1.45, 4), 4: (1.45, 4), 5: (1.45, 4), 6: (1.45, 4), 7: (1.45, 4),
         8: (1.5, 4), 9: (1.5, 4), 10: (1.55, 4), 11: (1.55, 4), 12: (1.55, 5), 13: (1.55, 5)}
# How much Bitcoin usually moves in each half hour of the week in New York, against an average half hour.
CLOCK = (
    # Monday to Friday
    .6001, .6033, .6629, .6734, .6440, .6293, .6197, .6294, .6728, .6713, .6271, .6296, .6499, .6660, .6991, .8398,
    1.1624, 1.4152, 2.1702, 3.4121, 3.6101, 3.0268, 2.5924, 2.2004, 1.8327, 1.6254, 1.5688, 1.4893, 1.3432, 1.1902,
    1.1281, 1.0931, .8986, .6614, .5922, .7083, .8528, .8470, .7298, .6874, .7783, .9002, .9786, .9384, .8265, .7427,
    .6823, .6343,
    # Saturday
    .3413, .3685, .3778, .2805, .2136, .2610, .3469, .3730, .3220, .2925, .2773, .2530, .2620, .2463, .1947, .1772,
    .1940, .2281, .2778, .3135, .3660, .4931, .5732, .5428, .4963, .4239, .3726, .4052, .4255, .4001, .3451, .2718,
    .3483, .5142, .5547, .5202, .4220, .3291, .3005, .2772, .2822, .3272, .4642, .5820, .4811, .3082, .2290, .2004,
    # Sunday
    .2031, .2422, .2576, .2270, .2093, .1932, .1830, .1816, .1881, .1957, .2003, .2319, .2450, .2375, .2500, .2897,
    .3631, .4080, .3857, .4422, .5763, .5793, .5571, .5628, .4870, .4388, .4399, .4357, .3957, .3444, .3441, .3449,
    .4438, .6520, .9130, 1.8464, 2.7166, 2.2358, 1.6014, 1.6827, 1.8776, 1.8334, 1.6855, 1.6219, 1.4450, 1.1958,
    1.0269, .8102,
)


class Index:
    """One Bitcoin price for each second. A gap of up to five seconds repeats the last price."""

    def __init__(self):
        self.prices = {}

    def add(self, second, price):
        """The first price recorded for a second counts."""
        self.prices.setdefault(second, price)

    def forget(self, before):
        self.prices = {second: price for second, price in self.prices.items() if second >= before}

    def at(self, second):
        for back in range(FILL + 1):
            price = self.prices.get(second - back)
            if price is not None:
                return price
        return None

    def variances(self, end, windows=tuple(WINDOWS)):
        """The variance per second over several windows of minutes that end at `end`. None where too much is missing."""
        found, total, known, second = {}, 0.0, 0, end
        for minutes in sorted(windows):
            while second > end - 60 * minutes:
                now, before = self.at(second), self.at(second - STEP)
                if now is not None and before is not None:
                    total += (now - before) ** 2
                    known += 1
                second -= 1
            found[minutes] = total / known / STEP if known >= KNOWN * 60 * minutes else None
        return found

    def moves(self, moment, minutes, ended=60):
        """The largest move over this many minutes among those that ended in the last hour, between two minute ends."""
        moves = []
        for back in range(ended):
            now, before = self.at(moment - 60 * back - 1), self.at(moment - 60 * (back + minutes) - 1)
            if now is not None and before is not None:
                moves.append(abs(now - before))
        return max(moves) if len(moves) >= KNOWN * ended else None


def new_york(moment):
    return datetime.fromtimestamp(moment, NEW_YORK)


def weekend(moment):
    return new_york(moment).weekday() >= 5


def clock(moment, minutes=1):
    """How busy the minutes from this moment on usually are."""
    total = 0.0
    for minute in range(minutes):
        local = new_york(moment + 60 * minute)
        total += CLOCK[48 * max(0, local.weekday() - 4) + 2 * local.hour + local.minute // 30]
    return total / minutes


def room(minute):
    """Seconds in which the price can still change the result. The result is the average of the last minute."""
    return max(900 - 60 * minute - 40, 20)


def forecast(variances, moment, minute):
    """The likely variance per second for the rest of the game."""
    left = 15 - minute
    total = CONSTANT + HORIZON * math.log(left / 6)
    for minutes, weight in WINDOWS.items():
        usual = clock(moment - 60 * minutes, minutes)
        total += weight * (math.log(max(variances[minutes] / CANDLES, .001)) - math.log(usual))
    return math.exp(total) * max(clock(moment, left), .05)


def student(x, degrees):
    """Student's distribution with 4 or 5 degrees of freedom, in closed form."""
    if degrees == 4:
        part = x / math.sqrt(4 + x * x)
        return .5 + .75 * (part - part ** 3 / 3)
    angle = math.atan(x / math.sqrt(5))
    return .5 + (angle + math.sin(angle) * (math.cos(angle) + math.cos(angle) ** 3 * 2 / 3)) / math.pi


def chance(lead, variance, minute):
    """The chance that the leader still leads at the end."""
    width, degrees = TAILS[minute]
    size = lead / math.sqrt(variance * room(minute))
    return student(size / width * math.sqrt(degrees / (degrees - 2)), degrees)


def normal_chance(lead, variances, minute):
    """A second opinion from the last 5 and 15 minutes only, without the week and without fat tails."""
    return NORMAL.cdf(lead / math.sqrt(math.sqrt(variances[5] * variances[15]) * room(minute)))
