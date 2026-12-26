"""Every practice account in one list, sorted any way the owner likes.

They started on different days and with different money, so this list sorts and never names a winner. The Ranking page does that.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import re

from ..favorites.recipes import KEYS as FAVORITES
from ..favorites.report import RECENT
from ..lab_plan import ALL, boundary
from ..quiet import RECIPES as FIRST_ACCOUNTS
from ..time_utils import parse_utc, utc_now
from ..value.recipes import KEYS as VALUE
from . import words
from .data import FIRST

# Address, heading and whether the biggest number is the best one.
COLUMNS = (("return", "Return", True), ("net", "After fees", True), ("day", "Last 24 hours", True), ("week", "Last 7 days", True),
           ("trades", "Trades", True), ("won", "Won", True), ("drop", "Biggest drop", False), ("fee", "Fees per trade", False))
SORTS = {"name": False, **{key: biggest for key, _, biggest in COLUMNS}}
HOURS = dict(day=24, week=168)
STATES = {"settled", "open", "missed"}
DAMAGED = (KeyError, ValueError, TypeError, AttributeError, ArithmeticError)
KINDS = {**dict.fromkeys(FAVORITES, "Five-minute favorite"), **dict.fromkeys(VALUE, "Cheap leader")}
SHORT_OF_MONEY = {"bankrupt": "Out of money", "budget_too_small": "Too little money left to buy"}


def number(value):
    """A damaged number leaves its account out. Sorting could not place it."""
    found = D(value)
    if not found.is_finite() or abs(found) >= 10**9:
        raise ValueError("Not a possible amount")
    return found


def row(key, link, raw, since, *, counts, drop, recent, note=None):
    """One account. What it cannot know yet, such as the share of trades won before the first trade, is None.

    The counts go from the fewest to the most: won, finished, bought and so on.
    """
    start, net, steps = number(raw["start"]), number(raw["net"]), [raw[name] for name in counts]
    if start < D(".01") or not all(type(n) is int for n in steps) or steps != sorted(steps) or steps[0] < 0:
        raise ValueError("Not a possible account")
    won, done, paid = steps[:3]
    return dict({"return": 100 * net / start}, key=key, link=link, name=words.name(key), kind=KINDS.get(key), note=note, start=start, since=since, net=net, trades=done,
                won=D(100 * won) / done if done else None, drop=100 * number(raw[drop]) / start if done else None,
                fee=number(raw["fees"]) / paid if done else None, **recent)


def account_recent(report, key):
    """The Fair test worker adds these up from the accounts' own records every minute."""
    found = dict.fromkeys(HOURS)
    for name, hours in HOURS.items():
        try:
            window = report["rows"][key][str(hours)]
            found[name] = number(window["net"]) if window["known"] is True else None
        except DAMAGED:
            continue
    return found


def games_recent(detail, raw, now):
    """Added up from the account's newest games. A window those games don't reach back to is unknown.

    The worker writes this file just before the totals, so for a moment the two can disagree. Then it is unknown too.
    """
    end, found = boundary(now), dict.fromkeys(HOURS)
    try:
        if (detail["key"], detail["total"]) != (raw["key"], raw["qualified"]) or not raw["settled"]:
            return found
        # The file holds every game, or the newest ones when there are many.
        if not len({g["ticker"] for g in detail["rows"]}) == len(detail["rows"]) == min(detail["total"], RECENT) or not {g["state"] for g in detail["rows"]} <= STATES:
            return found
        games = [(parse_utc(g["closed"]), number(g["net"]) if g["state"] == "settled" else D(0)) for g in detail["rows"]]
        for name, hours in HOURS.items():
            start = end - timedelta(hours=hours)
            if detail["total"] == len(games) or games[-1][0] <= start:
                found[name] = sum((net for closed, net in games if start < closed <= end), D(0))
    except DAMAGED:
        return dict.fromkeys(HOURS)
    return found


def natural(name):
    """5% comes before 10%."""
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"([0-9]+)", name)]


def order(rows, sort, back):
    """Best first, or the other way around. Unknown values stay at the end either way."""
    if sort == "name":
        return sorted(rows, key=lambda r: natural(r["name"]), reverse=back)
    known = sorted((r for r in rows if r[sort] is not None), key=lambda r: natural(r["name"]))
    known.sort(key=lambda r: r[sort], reverse=SORTS[sort] != back)
    return known + sorted((r for r in rows if r[sort] is None), key=lambda r: natural(r["name"]))


def listing(files, sort="return", back=False):
    now, rows, trouble, missing, first = utc_now(), [], [], [], [r.key for r in FIRST_ACCOUNTS]
    recent = files.read("lab/recent.json")
    recent = recent if files.fresh(recent, 300) else None

    def collect(title, report, stamp, seconds, name, expected, build):
        """Add one group. The page names a group that is silent or missing, and any account it had to leave out."""
        found, given = {}, (report or {}).get(name)
        given = [r for r in given if isinstance(r, dict)] if isinstance(given, list) else []
        for key in expected:
            same = [r for r in given if r.get("key") == key]
            try:
                if len(same) == 1:
                    found[key] = build(key, same[0])
            except DAMAGED:
                continue
        if not found:
            trouble.append(dict(title=title, at=None))
            return
        if not files.fresh(report, seconds, stamp):
            trouble.append(dict(title=title, at=report.get(stamp)))
        missing.extend(words.name(key) for key in expected if key not in found)
        rows.extend(found.values())

    def account(key, raw):
        return row(key, f"/compare/recipes/{key}", raw, raw.get("since"), counts=("wins", "trades", "trades"), drop="drawdown",
                   recent=account_recent(recent, key))

    def by_game(report, link, *folder):
        """Accounts whose worker also publishes their newest games."""
        live = files.fresh(report, 100)

        def build(key, raw):
            detail = files.read(*folder, key + ".json") if live else None
            return row(key, f"{link}/{key}", raw, report.get("boundary"), counts=("wins", "settled", "entered", "qualified"), drop="max_drawdown",
                       note=SHORT_OF_MONEY.get(raw.get("status")), recent=games_recent(detail, raw, now))
        return build

    favorites, value = files.read("favorites/forward.json"), files.read("value/results.json")
    collect("The first practice accounts", files.read(FIRST), "as_of", 45, "accounts", first, account)
    collect("The other practice accounts", files.read("comparisons/results.json"), "as_of", 45, "accounts", [k for k in ALL if k not in first], account)
    collect("Five-minute favorites", favorites, "at", 100, "recipes", list(FAVORITES),
            by_game(favorites, "/compare/favorites/forward", "favorites/forward"))
    collect("Cheap leaders", value, "at", 100, "recipes", list(VALUE), by_game(value, "/compare/value", "value/recipes"))
    return dict(rows=order(rows, sort, back), trouble=trouble, missing=missing)
