"""What is known about a game at the end of a minute. Every recipe decides from these facts and from nothing else.

A core number that is missing means the minute is skipped. A reason or check that cannot be tested does not count.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal as D
import json
import math
from statistics import median

from .model import NORMAL, chance, clock, forecast, normal_chance, room, weekend

GAME = 900
# How the market's own chance is mixed with the model's: a normal and a more cautious opinion.
MARKET, CAUTIOUS = .7, .85
# No chance is ever treated as closer to certain than this.
SURE = .002
WIDEST = D(".02")
REASONS = ("held", "paused", "own_lead", "off_guard", "big_discount", "calm")
CHECKS = ("calm", "chance", "quiet_time", "beats_last_hour", "far_enough", "never_weak", "picking_up", "overpriced")


@dataclass(frozen=True)
class Facts:
    minute: int
    side: str
    # The leader's own prices, in dollars.
    bid: D
    ask: D
    mid: D
    # The Bitcoin index, the price to beat, and how far the index is past it in the leader's favor.
    index: float
    strike: float
    lead: float
    # The chance that the leader wins: from the forecast, and from the last 15 minutes alone.
    chance: float
    second: float
    # What one contract is worth above its price: with the market's opinion mixed in, with more of it, and without it.
    edge: float
    cautious: float
    discount: float
    clock: float
    weekend: bool
    tight: bool
    value: bool
    again: bool
    reasons: tuple
    checks: tuple

    def between(self, first, last, low, high):
        """Both prices quoted close together, in these minutes and at this price to buy, in cents."""
        return self.tight and first <= self.minute <= last and D(low) <= 100 * self.ask <= D(high)

    def text(self):
        return json.dumps(asdict(self), default=str, allow_nan=False)

    @classmethod
    def load(cls, saved):
        """What `text` wrote, as JSON reads it back."""
        return cls(**{**saved, **{k: D(saved[k]) for k in ("bid", "ask", "mid")},
                      **{k: tuple(saved[k]) for k in ("reasons", "checks")}})


@dataclass(frozen=True)
class Earlier:
    """What later games need to know about a finished one."""
    strike: float
    five: Facts | None = None
    eight: Facts | None = None


def fee(price):
    return .07 * price * (1 - price)


def blend(market, model, weight):
    """Two chances mixed by their odds."""
    odds = 0.0
    for part, share in ((market, weight), (model, 1 - weight)):
        part = min(max(part, SURE), 1 - SURE)
        odds += share * math.log(part / (1 - part))
    return 1 / (1 + math.exp(-odds))


def upset(opened, strike, earlier):
    """A leader that cost 80 cents or more after minute 8 lost one of the last two games.

    Each game starts at the final price of the one before it, so the result is known as soon as the next game opens.
    """
    final = strike
    for back in (1, 2):
        game = earlier.get(opened - GAME * back)
        if game and final is not None and game.eight and game.eight.ask >= D(".80"):
            if game.eight.side != ("yes" if final >= game.strike else "no"):
                return True
        final = game.strike if game else None
    return False


def overpriced(opened, earlier, index):
    """In recent games the market expected at least as much movement after minute 5 as really came. None if unknown."""
    ratios = []
    for back in range(1, 17):
        start = opened - GAME * back
        game = earlier.get(start)
        five = game and game.five
        if not five or not D(".70") <= five.mid <= D(".985") or five.lead <= 0:
            continue
        real = index.variances(start + GAME - 1, (10,))[10]
        if real:
            expected = five.lead / (NORMAL.inv_cdf(float(five.mid)) * math.sqrt(room(5)))
            ratios.append(math.log(expected / math.sqrt(real)))
    return median(ratios[:8]) >= 0 if len(ratios) >= 4 else None


def judge(minute, opened, newest, bids, index, strike, lowest, past, shaken, costly):
    """The facts at the end of a minute, or the reason why it cannot be judged.

    `newest` is the second of the newest index price known by then and `bids` the best bids for Up and Down.
    `lowest(side, seconds)` is the side's lowest best bid over the last seconds, `past` holds the facts of this game's
    earlier minutes, and `shaken` and `costly` are what `upset` and `overpriced` said about the games before.
    """
    moment = opened + 60 * minute
    yes, no = bids
    if yes is None or no is None:
        return "no_prices"
    middle = (yes + 1 - no) / 2
    side = "yes" if middle >= D(".5") else "no"
    bid, ask, mid = (yes, 1 - no, middle) if side == "yes" else (no, 1 - yes, 1 - middle)
    price, spread = index.at(newest), ask - bid
    variances = index.variances(newest)
    # A window without any movement says that the feed stood still, not that Bitcoin did.
    if price is None or not all(variances.values()):
        return "index_history"
    sign = 1 if side == "yes" else -1
    lead = (price - strike) * sign
    model = chance(lead, forecast(variances, moment, minute), minute)
    second = normal_chance(lead, variances, minute)
    paid = float(ask) + fee(float(ask))
    edge = blend(float(mid), model, MARKET) - paid
    cautious = blend(float(mid), model, CAUTIOUS) - paid
    discount = min(model, second) - float(ask)
    busy = clock(moment)
    free = weekend(moment)

    def own(facts):
        """This side's middle price at an earlier minute."""
        return facts.mid if facts.side == side else 1 - facts.mid

    start, jump, moved = index.at(opened - 1), index.moves(moment, 5), index.moves(moment, 15 - minute)
    before, held = past.get(minute - 1), past.get(minute - 2)
    fast, hour = variances[5], variances[60]
    low = {seconds: lowest(side, seconds) for seconds in (120, 240)}
    steady = low[120] is not None and mid - low[120] < D(".05")
    settled = fast <= .65 ** 2 * hour and jump is not None and jump >= 2 * math.sqrt(300 * hour)
    reasons = dict(
        held=held is not None and held.side == side and held.edge >= 0,
        paused=before is not None and mid <= own(before),
        own_lead=start is not None and (start - strike) * sign < .3 * lead,
        off_guard=free or busy > 1.3 or shaken or settled,
        big_discount=discount >= .05 and edge >= .01,
        calm=steady or low[240] is not None and mid - low[240] < D(".08"))
    weakest = lowest(side, 60 * (minute - 1)) if minute > 1 else None
    checks = dict(
        calm=steady,
        chance=model >= float(ask),
        quiet_time=busy < .8,
        beats_last_hour=moved is not None and lead >= moved,
        far_enough=all(lead >= 1.65 * math.sqrt(variances[w] * room(minute)) for w in (5, 15, 60)),
        never_weak=weakest is not None and weakest >= D(".60"),
        picking_up=fast > hour,
        overpriced=costly is True)
    tight = 0 < spread <= WIDEST
    value = tight and minute <= 9 and D(".80") <= ask <= D(".985") and (edge >= .005 or discount >= .03)
    first = next((past[m] for m in sorted(past) if past[m].value), None)
    return Facts(
        minute=minute, side=side, bid=bid, ask=ask, mid=mid, index=price, strike=strike, lead=lead, chance=model,
        second=second, edge=edge, cautious=cautious, discount=discount, clock=busy, weekend=free, tight=tight, value=value,
        # It was already cheap at least two minutes ago, on the same side.
        again=value and first is not None and first.side == side and minute - first.minute >= 2,
        reasons=tuple(k for k in REASONS if reasons[k]), checks=tuple(k for k in CHECKS if checks[k]))
