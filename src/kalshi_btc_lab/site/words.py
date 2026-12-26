"""Every sentence the site builds from numbers. Short words, real units, and never a guess about something unknown."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal as D, InvalidOperation, ROUND_CEILING
import re

from ..favorites.recipes import KEYS as FAVORITES
from ..lab_plan import catalog
from ..time_utils import parse_utc, resolve_timezone, utc_now
from ..value.recipes import KEYS as VALUE
from ..value.words import rule as value_rule

CATALOG = {r["key"]: r for r in catalog()}
SPECIAL = {"hold": "Original, then wait", "later_hold": "Start later, then wait", "no_stop": "Aim for 3%, no loss limit"}


def name(key):
    if key in SPECIAL:
        return SPECIAL[key]
    if key in FAVORITES:
        return f"${FAVORITES[key].gap} gap, {FAVORITES[key].percent}% of money"
    if key in VALUE:
        return VALUE[key].name
    if key in CATALOG:
        return CATALOG[key]["name"].replace(" · ", ", ")
    return "Removed recipe"  # An old test can still name one.


def number(value):
    try:
        found = D(str(value))
    except (InvalidOperation, ValueError):
        return None
    return found if found.is_finite() else None


def money(value, sign=False):
    """Dollars and cents. Amounts under a cent keep four digits, so they never look like nothing."""
    n = number(value)
    if n is None:
        return "Unknown"
    places = 4 if 0 < abs(n) < D(".005") else 2
    text = f"${abs(round(n, places)):,.{places}f}"
    return ("−" if n < 0 else "+" if sign and n > 0 else "") + text


def percent(value, sign=False):
    """One decimal. A dash says there is nothing to measure."""
    n = number(value)
    if n is None:
        return "–"
    n = round(n, 1)
    return ("−" if n < 0 else "+" if sign and n > 0 else "") + f"{abs(n):,.1f}%"


def result(value):
    """Made, lost or even. The word always comes with the color."""
    n = number(value)
    if n is None:
        return "Unknown"
    return f"Made {money(n)}" if n > 0 else f"Lost {money(-n)}" if n < 0 else "Even"


def tone(value):
    n = number(value)
    return "" if not n else "made" if n > 0 else "lost"


def needed(value):
    """The least anyone could type to cover this. Rounding down would show an amount that is not enough."""
    return money(D(value).quantize(D(".01"), ROUND_CEILING))


def cents(price, digits=1):
    n = number(price)
    if n is None:
        return "Unknown"
    return f"{(n * 100).quantize(D(1).scaleb(-digits)).normalize():f}¢"


def count(value, one, many=None):
    n = number(value) or D(0)
    shown = f"{n.normalize():,f}" if n % 1 else f"{int(n):,}"
    return f"{shown} {one if n == 1 else many or one + 's'}"


def side(value):
    return {"yes": "Up", "no": "Down"}.get(value, "Unknown")


class Clock:
    """Times in the owner's time zone, always written the same way."""

    def __init__(self, zone):
        self.zone = resolve_timezone(zone)

    def local(self, value):
        when = value if isinstance(value, datetime) else parse_utc(value)
        return when.astimezone(self.zone) if when else None

    def time(self, value):
        when = self.local(value)
        return f"{when.hour % 12 or 12}:{when:%M %p}" if when else "Unknown"

    def day(self, value):
        when = self.local(value)
        return f"{when:%b} {when.day}" if when else "Unknown"

    def full(self, value):
        when = self.local(value)
        return f"{self.day(value)}, {self.time(value)}" if when else "Unknown"

    def ago(self, value, now=None):
        when = parse_utc(value) if not isinstance(value, datetime) else value
        if not when:
            return "never"
        seconds = max(0, int(((now or utc_now()) - when).total_seconds()))
        if seconds < 90:
            return count(seconds, "second") + " ago"
        if seconds < 5400:
            return count(seconds // 60, "minute") + " ago"
        return self.full(when)


def rule(key):
    """What a recipe does, in two or three sentences."""
    if key in VALUE:
        return value_rule(key)
    r = CATALOG.get(key)
    if not r:
        return "This recipe is no longer in the app."
    start = f"From minute {r['minute']} to minute 14, it buys the side that costs {r['low']:g}¢ to {r['high']:g}¢ when prices are calm."
    if r["goal"] or r["entry_goal"]:
        start += f" It only buys if a {r['goal'] or r['entry_goal']}% profit is still possible."
    if r["hold"]:
        return start + " Then it waits for the result."
    return start + f" It tries to sell when it is up {r['goal']}% or after {count(r['minutes'], 'minute')}. With 15 seconds left it tries to sell no matter what."


def band(key):
    r = CATALOG.get(key)
    return (r["low"], r["high"]) if r else (0, 100)


LOOKS = {
    "restart": "The app restarted during this game.",
    "broken": "Prices started late or broke during this game.",
    "late": "It was too late in the game to buy.",
    "warming": "It needs about 12 seconds of steady prices before it can buy.",
    "topped": "That side already cost 96¢ or more earlier in this game, so this recipe leaves it alone.",
    "jumpy": "The price was jumping around too much.",
    "slipping": "The price was slipping the wrong way.",
    "thin": "Too few contracts were for sale at a close price.",
    "close": "It looked right for a moment, but not long enough to buy.",
}


def look(key, seen, now=False):
    """Why a recipe has not bought, from the closest it came."""
    if not seen:
        return "It is watching for the right price." if now else "No price fit this recipe."
    code = seen.get("code")
    if code == "early":
        return f"It starts buying at minute {CATALOG[key]['minute']}." if now and key in CATALOG else "The price never settled in time."
    if code == "price":
        ask = number(seen.get("ask"))
        if ask is None:
            return "Nobody was selling."
        if key not in CATALOG:
            return "No price fit this recipe."
        verb, (low, high) = "costs" if now else "cost", band(key)
        limit = f"pays {high:g}¢ at most" if ask * 100 > D(str(high)) else f"starts at {low:g}¢"
        return f"{side(seen.get('side'))} {verb} {cents(ask)} and this recipe {limit}."
    text = LOOKS.get(code, "No price fit this recipe.")
    if now and code in ("restart", "broken"):
        return text + " It will buy again next game."
    if now:
        text = (text.replace("It was too late", "It is too late").replace("was jumping", "is jumping").replace("was slipping", "is slipping")
                .replace("were for sale", "are for sale").replace("It looked right for a moment, but not long enough to buy.", "The price looks right. It is checking before it buys."))
    return text


def event(key, size, e, *, live=False, cap=None):
    """One sentence for what happened in one game, plus what it could gain or lose while it waits."""
    if not e:
        return "Waiting for the next game."
    state, qty = e.get("state"), number(e.get("qty")) or D(0)
    want = side((e.get("signal") or {}).get("side"))
    limit = (e.get("signal") or {}).get("limit")
    if state in ("held", "closed", "unknown") and qty > 0:
        bought = f"Bought {count(qty, want_side(e), want_side(e))} at {cents(e['price'])}"
        tried = number(e.get("tried"))
        if tried and qty < tried:
            bought += f" (wanted {tried.normalize():f})"
        if state == "held":
            cost, back, left = number(e.get("cost")) or D(0), number(e.get("received")) or D(0), number(e.get("left"))
            left = qty if left is None else left
            sold = f" Sold {(qty - left).normalize():f} early." if left < qty else ""
            if not live:
                return f"{bought}.{sold} Waiting for the result."
            return f"{bought}.{sold} Waiting for the result. {outcome(left + back - cost)} if {want_side(e)} wins and {outcome(back - cost).lower().replace('it ', '')} if not."
        if state == "unknown":
            left = number(e.get("left"))
            why = (f"Sold {(qty - left).normalize():f} early. The result for the rest never arrived, so no more money came back." if left is not None and left < qty
                   else "The result never arrived, so the cost stays spent.") if e.get("reason") == "unconfirmed_result" else "The record is incomplete, so the result is unknown."
            return f"{bought}. {why}"
        return f"{bought}. {ending(e)} {result(e.get('net'))} after fees."
    if state == "pending" and qty > 0:
        return f"Bought {count(qty, want_side(e), want_side(e))} at {cents(e['price'])}. Trying to sell. Waiting to hear back."
    if state == "pending":
        return f"Order sent for {want_side(e)} at up to {cents(e.get('limit'))}. Waiting to hear back."
    if state == "miss":
        return f"Tried {want_side(e)} at up to {cents(e.get('limit'))}, but none were left. One try per game."
    if state == "unknown":
        return "The price went missing while an order was on its way, so nobody can say if it filled. No money was used."
    seen = f"{want} looked right at {cents(limit)}, but " if limit else ""
    asked = f"{size} contracts" if size != 1 else "one contract"
    reasons = {
        "cash": f"Skipped. {seen or 'There was '}{'there was ' if seen else ''}not enough pretend money left for {asked}.",
        "cap": f"Skipped. {seen or ''}{'that' if seen else 'That'} would go over the {money(cap)} game limit." if cap else "Skipped. That would go over the game limit.",
        "opposite": "Skipped. Another slot in this test already bought the other side.",
        "busy": "Skipped. Another slot was placing its order at that moment.",
        "settling": "Skipped. It was still waiting for an earlier game's result.",
        "recheck": f"Skipped. {seen or ''}{'the' if seen else 'The'} price changed during the last check.",
        "goal": "Skipped. The price left no room to reach the profit goal.",
        "broken": "Something went wrong with this recipe's slot in this game, so it bought nothing.",
        "fee": "Skipped. Kalshi's fee was not the usual one, and Live would not buy either.",
    }
    if state in reasons:
        return reasons[state]
    if live:
        return look(key, e.get("look"), now=True)
    if (e.get("look") or {}).get("code") in ("restart", "broken"):
        return "Skipped."  # The game's own note says why.
    return "Skipped. " + look(key, e.get("look"))


def outcome(value):
    return f"It makes {money(value)}" if value > 0 else f"It loses {money(-value)}" if value < 0 else "It breaks even"


def want_side(e):
    return side(e.get("side"))


def ending(e):
    reason = e.get("reason") or ""
    if reason == "market_settlement":
        qty, back, left = number(e.get("qty")) or D(0), number(e.get("received")) or D(0), e.get("won")
        # The Fair test does not save who won. All or nothing says it. Anything between came partly from a sale.
        won = left if left is not None else True if back == qty else False if not back else None
        return "The game ended." if won is None else f"{want_side(e)} {'won' if won else 'lost'}."
    if reason.startswith("target"):
        return "Sold at its profit goal."
    if reason == "time_deadline":
        return "Sold when its time ran out."
    return "The trade ended."


ISSUES = {
    "restart": "The app restarted during this game, so it is not counted.",
    "none": "No usable prices arrived, so this game is not counted.",
    "late": "Prices started more than 5 seconds late, so buying was off.",
    "gap": "Prices broke or paused for 5 seconds or more, so this game is not counted.",
    "slot": "Something went wrong with a slot, so this game is not counted.",
    "order": "Nobody can say what one order did, so this game is not counted.",
    "result": "The result never arrived, so this game is not counted.",
    "update": "An app update ended this test before this game was finished and saved, so it is not counted.",
    "missed": "The app was off or had no prices for the whole game.",
}
SKIPS = {
    "skip": "No price fit the recipe", "cash": "Not enough money", "cap": "Over the game limit", "opposite": "Other side already bought",
    "busy": "Another slot was ordering", "settling": "Waiting for an earlier result", "recheck": "Price changed at the last check",
    "broken": "Something went wrong", "goal": "No room for the goal", "fee": "Unusual fee", "miss": "Tried, none left",
}
STATES = {
    "unopened": "This test's saved wallet can't be opened. Trying again", "scheduled": "Starts soon", "running": "Running", "stopping": "Stopping after this game", "settling": "Waiting for the last results",
    "finished": "Finished", "stopped": "Stopped early", "cancelled": "Cancelled", "interrupted": "Ended by an app update",
}
TICKER = re.compile(r"KXBTC15M-[0-9]{2}[A-Z]{3}[0-9]{6}-[0-9]{2}")
