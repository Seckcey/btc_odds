"""Turn a decision into paper purchases, with the same practice broker as the five-minute favorites."""
from __future__ import annotations

from decimal import Decimal as D, ROUND_FLOOR

from ..favorites.execution import affordable, fill
from .recipes import ceiling


def attempt(recipe, share, market, facts, at, cash, worth, signal, arrival):
    """Spend a share of the account at the end of a minute. Open positions count at what they cost."""
    budget = min(cash, worth * share).quantize(D(".0001"), rounding=ROUND_FLOOR)
    entry = dict(recipe=recipe.key, state="missed", side=facts.side, share=str(share), budget=str(budget))
    limit = ceiling(facts.ask)
    count = affordable(limit, budget, signal.fee)
    if not count:
        return dict(entry, reason="budget_too_small")
    return {**entry, **fill(recipe.key, market, facts.side, at, budget, count, limit, signal.fee, arrival)}
