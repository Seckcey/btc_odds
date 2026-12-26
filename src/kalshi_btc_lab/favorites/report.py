"""Turn one ledger into sortable results. Nothing here can change a wallet."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal as D
import json

from ..lab_plan import atomic
from ..time_utils import parse_utc, utc_iso
from .recipes import RECIPES, ROUND, START
from .rules import RULES

ZERO = D(0)
RECENT = 200
POINTS = 1000


def money(value):
    return None if value is None else format(D(value).quantize(D(".0001")), "f")


def percent(part, whole):
    return round(float(100 * part / whole), 2) if whole else None


def settled(entries):
    return sorted((e for e in entries if e["state"] == "settled"), key=lambda e: (e["settled"], e["ticker"]))


def profit(entry):
    return D(entry["payout"]) - D(entry["cost"])


def curve(entries, start=START):
    """The balance after each settlement."""
    balance, points = start, []
    for e in settled(entries):
        balance += profit(e)
        points.append((e["settled"], balance))
    return points


def totals(entries, cash, start=START):
    """The numbers of one account. Open positions count at cost until the official result."""
    done = settled(entries)
    results = [profit(e) for e in done]
    wins, losses = [r for r in results if r > 0], [r for r in results if r < 0]
    held = [e for e in entries if e["state"] == "open"]
    missed = Counter(e["reason"] for e in entries if e["state"] == "missed")
    at_risk = sum((D(e["cost"]) for e in held), ZERO)
    net = sum(results, ZERO)
    peak, drop, drop_percent = start, ZERO, 0.0
    for _, balance in curve(entries, start):
        peak = max(peak, balance)
        drop = max(drop, peak - balance)
        drop_percent = max(drop_percent, percent(peak - balance, peak))
    # No money left and nothing still to settle. Below $1 a wallet can still afford cheaper contracts, so a small
    # balance alone is never bankrupt. These are labels only. No money is added and no opportunity is skipped.
    bankrupt = not held and cash <= 0
    # An opportunity without a reliable book sets no budget, so it says nothing about what the wallet can afford.
    sized = [e for e in entries if e["budget"] is not None]
    stuck = bool(sized) and sized[-1]["reason"] == "budget_too_small"
    return dict(
        start=money(start), balance=money(cash + at_risk), available=money(cash), at_risk=money(at_risk),
        net=money(net), roi_percent=percent(net, start),
        settled=len(done), wins=len(wins), losses=len(losses), win_rate_percent=percent(len(wins), len(done)),
        average_win=money(sum(wins, ZERO) / len(wins)) if wins else None,
        average_loss=money(sum(losses, ZERO) / len(losses)) if losses else None,
        largest_loss=money(min(losses)) if losses else None,
        max_drawdown=money(drop), max_drawdown_percent=drop_percent,
        fees=money(sum((D(e["fees"]) for e in done + held), ZERO)),
        qualified=len(entries), entered=len(done) + len(held), open=len(held),
        partial=sum(D(e["quantity"]) < D(e["requested"]) for e in done + held),
        missed=sum(missed.values()), missed_reasons=dict(sorted(missed.items())),
        budget_too_small=missed["budget_too_small"], bankrupt=bankrupt, bankrupt_since=done[-1]["settled"] if bankrupt and done else None,
        status="bankrupt" if bankrupt else "budget_too_small" if stuck else "active")


def score(recipe, entries, cash):
    """One comparison row."""
    return dict(key=recipe.key, name=recipe.name, gap=recipe.gap, percent=recipe.percent, **totals(entries, cash))


def thinned(points):
    """A balance line with a bounded number of points. The newest one always stays."""
    points = [(at, money(balance)) for at, balance in points]
    shown = points[::-(-len(points) // POINTS) or 1]
    return shown if not points or shown[-1] == points[-1] else shown + [points[-1]]


def coverage(ledger):
    """Every recorded game is evaluated, unpriced or excluded. Slots without any market record are counted too."""
    states, excluded, unpriced = Counter(), Counter(), Counter()
    for state, reason, count in ledger.tally():
        states[state] += count
        if state == "excluded":
            excluded[reason] += count
        if state == "unpriced":
            unpriced[reason] += count
    first, last, seen = ledger.span()
    expected = 0
    if first:
        start = min(parse_utc(first), ledger.boundary) if ledger.mode == "forward" else parse_utc(first)
        expected = int((parse_utc(last) - start) / ROUND) + 1
    return dict(first=first, last=last, expected=expected, missing=max(0, expected - seen),
                games=sum(states.values()), evaluated=states["evaluated"], unpriced=states["unpriced"],
                excluded=states["excluded"], unpriced_reasons=dict(sorted(unpriced.items())),
                excluded_reasons=dict(sorted(excluded.items())))


def grouped(ledger):
    groups = {r.key: [] for r in RECIPES}
    for entry in ledger.entries():
        groups[entry["recipe"]].append(entry)
    return groups


def detail(recipe, entries, mode):
    """The newest opportunities and the balance line."""
    rows = []
    for e in reversed(entries[-RECENT:]):
        signal = json.loads(e["signal"])
        rows.append(dict({k: e[k] for k in ("ticker", "opened", "closed", "state", "reason", "side", "budget",
                                            "limit_price", "requested", "quantity", "cost", "fees", "payout", "settled")},
                         fills=json.loads(e["fills"] or "[]"), price=signal["price"], strike=signal["strike"],
                         gap=signal["gap"], net=money(profit(e)) if e["state"] == "settled" else None))
    return dict(mode=mode, key=recipe.key, name=recipe.name, start=money(START), curve=thinned(curve(entries)),
                total=len(entries), rows=rows)


class Publisher:
    """Recompute only after the ledger changes. Otherwise refresh the time and state."""

    def __init__(self, ledger, folder):
        self.ledger, self.folder = ledger, folder
        self.version, self.board = None, {}
        (folder / ledger.mode).mkdir(parents=True, exist_ok=True)

    def publish(self, state, now, **extra):
        ledger = self.ledger
        if self.version != ledger.version:
            version, groups = ledger.version, grouped(ledger)
            for r in RECIPES:
                atomic(self.folder / ledger.mode / f"{r.key}.json", detail(r, groups[r.key], ledger.mode))
            self.board = dict(computed_at=utc_iso(now), coverage=coverage(ledger),
                              recipes=[score(r, groups[r.key], ledger.cash[r.key]) for r in RECIPES])
            self.version = version
        atomic(self.folder / f"{ledger.mode}.json", dict(
            self.board, mode=ledger.mode, state=state, at=utc_iso(now), rules=RULES,
            boundary=utc_iso(ledger.boundary), created=ledger.created, **extra))
