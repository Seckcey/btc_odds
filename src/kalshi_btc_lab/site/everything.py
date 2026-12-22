"""Every practice account in one list, sorted any way the owner likes.

They started on different days and with different money, so this list sorts and never names a winner. The Ranking page does that.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import re

from ..favorites.recipes import KEYS as FAVORITES
from ..lab_plan import ALL, STRESS, boundary
from ..time_utils import parse_utc, utc_now
from . import words
from .data import FIRST

# Address, heading and whether the biggest number is the best one.
COLUMNS = (("return", "Return", True), ("net", "After fees", True), ("day", "Last 24 hours", True), ("week", "Last 7 days", True),
           ("trades", "Trades", True), ("won", "Won", True), ("drop", "Biggest drop", False), ("fee", "Fees per trade", False))
SORTS = {"name": False, **{key: biggest for key, _, biggest in COLUMNS}}
HOURS = dict(day=24, week=168)
DAMAGED = (KeyError, ValueError, TypeError, AttributeError, ArithmeticError)
SHORT_OF_MONEY = {"bankrupt": "Out of money", "budget_too_small": "Too little money left to buy"}


def row(key, link, raw, since, *, trades, drop, note, recent):
    """One account. What it cannot know yet, such as the share of trades won before the first trade, is None."""
    start, net, done = D(raw["start"]), D(raw["net"]), int(raw[trades])
    return dict({"return": 100 * net / start}, key=key, link=link, name=words.name(key), five=key in FAVORITES, note=note, start=start, since=since, net=net, trades=done,
                won=D(100 * int(raw["wins"])) / done if done else None, drop=100 * D(raw[drop]) / start if done else None,
                fee=D(raw["fees"]) / done if done else None, **recent)


def account_recent(report, key):
    """The Fair test worker adds these up from the accounts' own records every minute."""
    windows = ((report or {}).get("rows") or {}).get(key) or {}
    found = {name: windows.get(str(hours)) or {} for name, hours in HOURS.items()}
    return {name: D(w["net"]) if w.get("known") else None for name, w in found.items()}


def favorite_recent(detail, now):
    """Added up from the account's newest games. A window those games don't reach back to is unknown."""
    end, found = boundary(now), dict.fromkeys(HOURS)
    try:
        games = [(parse_utc(g["closed"]), D(g["net"]) if g["state"] == "settled" else D(0)) for g in detail["rows"]]
        for name, hours in HOURS.items():
            start = end - timedelta(hours=hours)
            if detail["total"] <= len(games) or games[-1][0] <= start:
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
    now, rows, trouble = utc_now(), [], []
    recent = files.read("lab/recent.json")
    recent = recent if files.fresh(recent, 300) else None

    def collect(title, report, stamp, seconds, lists, build):
        """Add one group. A damaged row is left out, and a silent or missing group is named on the page."""
        found, parts = [], [(report or {}).get(name) for name in lists]
        for raw in (r for part in parts if isinstance(part, list) for r in part):
            try:
                found.append(build(raw))
            except DAMAGED:
                continue
        if not found:
            trouble.append(dict(title=title, at=None))
        elif not files.fresh(report, seconds, stamp):
            trouble.append(dict(title=title, at=report.get(stamp)))
        rows.extend(found)

    def account(raw):
        key = raw["key"]
        ALL[key]
        return row(key, f"/compare/recipes/{key}", raw, raw.get("since"), trades="trades", drop="drawdown",
                   note="A what-if, not a recipe you can run" if key in STRESS else None, recent=account_recent(recent, key))

    favorites = files.read("favorites/forward.json")
    live = files.fresh(favorites, 100)

    def favorite(raw):
        key = raw["key"]
        FAVORITES[key]
        detail = files.read("favorites/forward", key + ".json") if live else None
        return row(key, f"/compare/favorites/forward/{key}", raw, favorites.get("boundary"), trades="settled", drop="max_drawdown",
                   note=SHORT_OF_MONEY.get(raw.get("status")), recent=favorite_recent(detail, now))

    collect("The first practice accounts", files.read(FIRST), "as_of", 45, ("accounts",), account)
    collect("The other practice accounts", files.read("comparisons/results.json"), "as_of", 45, ("accounts", "execution"), account)
    collect("Five-minute favorites", favorites, "at", 100, ("recipes",), favorite)
    return dict(rows=order(rows, sort, back), trouble=trouble)
