"""One fingerprint for everything that can change a decision, a fill or a payout of the value recipes.

Wording, reports and pages are left out. They can change without ending the experiment.
"""
from __future__ import annotations

from ..favorites.rules import fingerprint
from .recipes import protocol

MODULES = (
    "economics", "orderbook", "paper_broker", "quiet_worker", "time_utils",
    "favorites/execution", "favorites/source",
    "value/model", "value/facts", "value/recipes", "value/watch", "value/execution", "value/ledger", "value/forward",
    "value/rules",
)
RULES = fingerprint(settings=protocol(), modules=MODULES)
# Codes under which the very same rules ran before. Their wallets go on. Add a code here only if nothing changed for
# any recipe that stays.
EARLIER = ()
