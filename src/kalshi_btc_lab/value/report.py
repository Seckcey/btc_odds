"""Turn the ledger into results for the pages, and pass every decision on. Nothing here can change a wallet."""
from __future__ import annotations

from decimal import Decimal as D
import hashlib
import json

from ..favorites.recipes import ROUND
from ..favorites.report import RECENT, curve, money, profit, thinned, totals
from ..lab_plan import atomic
from ..quiet_worker import publish
from ..time_utils import parse_utc, utc_iso
from .recipes import KEYS, MINUTES, RECIPES, START, ZERO, ceiling
from .rules import RULES

ADDED = ("requested", "quantity", "cost", "fees")


def games(entries):
    """One row for each game. All purchases of a game win or lose together, so they count as one trade.

    A game in which every try failed stays in the list as a missed chance, with the reason of the last try.
    """
    found = {}
    for entry in entries:
        found.setdefault(entry["ticker"], []).append(entry)
    rows = []
    for tries in found.values():
        bought = [e for e in tries if e["state"] != "missed"]
        if not bought:
            rows.append(dict(tries[-1], buys=[]))
            continue
        row = dict(bought[0], buys=bought, reason=None, **{k: str(sum((D(e[k]) for e in bought), ZERO)) for k in ADDED})
        if row["state"] == "settled":
            row["payout"] = str(sum((D(e["payout"]) for e in bought), ZERO))
        rows.append(row)
    return rows


def buy(entry):
    """One purchase as the pages show it: what was paid, and what the recipe knew."""
    facts = json.loads(entry["facts"])
    return dict({k: entry[k] for k in ("minute", "share", "budget", "limit_price", "requested", "quantity", "cost", "fees")},
                fills=json.loads(entry["fills"] or "[]"), facts=facts)


def detail(recipe, rows):
    """The newest games and the balance line."""
    shown = [dict({k: r[k] for k in ("ticker", "opened", "state", "reason", "side", "quantity", "cost", "fees", "payout",
                                     "settled")},
                  closed=utc_iso(parse_utc(r["opened"]) + ROUND), buys=[buy(e) for e in r["buys"]],
                  net=money(profit(r)) if r["state"] == "settled" else None) for r in reversed(rows[-RECENT:])]
    return dict(key=recipe.key, name=recipe.name, start=money(START), curve=thinned(curve(rows, START)),
                total=len(rows), rows=shown)


def seal(told):
    """A checksum over the rest of a decision. Damage to any part of it shows."""
    return hashlib.sha256(json.dumps({k: v for k, v in told.items() if k != "seal"}, sort_keys=True).encode()).hexdigest()


def decision(row, minute, at, now, facts, reason, wanted):
    """What was decided for one minute. The live app buys only what stands here, and only under the same rules."""
    told = dict(
        rules=RULES, at=utc_iso(at), told=utc_iso(now), ticker=row["ticker"], open=row["open_time"], close=row["close_time"],
        kind=row["strike_type"], minute=minute, reason=reason, facts=json.loads(facts.text()) if facts else None,
        limit=str(ceiling(facts.ask)) if facts else None, wants={key: str(share) for key, share in wanted.items()})
    return dict(told, seal=seal(told))


def coverage(ledger):
    """How many games since the start were seen, and why some of their minutes could not be used."""
    skipped = {reason: count for reason, count in ledger.minutes.items() if reason}
    expected = 0
    if ledger.latest:
        expected = int((parse_utc(ledger.latest) - ledger.boundary) / ROUND) + 1
    return dict(games=ledger.games, missing=max(0, expected - ledger.games), minutes=sum(ledger.minutes.values()),
                per_game=len(MINUTES), skipped=dict(sorted(skipped.items())))


class Publisher:
    """Recompute only after the ledger changes. Otherwise refresh the time and state."""

    def __init__(self, ledger, folder):
        self.ledger, self.folder = ledger, folder
        self.version, self.board = None, {}
        (folder / "recipes").mkdir(parents=True, exist_ok=True)

    def tell(self, **news):
        publish(self.folder / "now.json", decision(**news))

    def publish(self, state, now):
        ledger = self.ledger
        if self.version != ledger.version:
            version, groups = ledger.version, {key: [] for key in KEYS}
            for entry in ledger.entries():
                if entry["recipe"] in groups:
                    groups[entry["recipe"]].append(entry)
            board = []
            for r in RECIPES:
                rows = games(groups[r.key])
                atomic(self.folder / "recipes" / f"{r.key}.json", detail(r, rows))
                board.append(dict(key=r.key, name=r.name, **totals(rows, ledger.cash[r.key], START)))
            self.board, self.version = dict(computed_at=utc_iso(now), recipes=board), version
        atomic(self.folder / "results.json", dict(
            self.board, mode="forward", state=state, at=utc_iso(now), rules=RULES, boundary=utc_iso(ledger.boundary),
            created=ledger.created, coverage=coverage(ledger)))
