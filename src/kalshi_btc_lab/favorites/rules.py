"""One fingerprint for everything that can change a decision, a fill or a payout.

The practice lab freezes its simulator the same way. A wallet scored by two versions of the shared broker, fees, book
or reader would mix two experiments, so its ledger refuses to open after such a change. Wording, reports, the page and
the evidence pack are left out. They can change without ending the experiment.
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

from .recipes import protocol

PACKAGE = Path(__file__).resolve().parents[1]
MODULES = (
    "economics", "orderbook", "paper_broker", "quiet_worker", "time_utils",
    "favorites/execution", "favorites/source", "favorites/ledger", "favorites/history", "favorites/forward",
    "favorites/rules",
)
# These files also serve the collector and other pages. Only the parts used here are frozen.
PARTS = {
    "collectors/ws_adapter": ("MAX_PLAUSIBLE_BRTI_PRICE", "_valid_optional_pos_float_str", "_valid_optional_nonneg_int",
                              "parse_cfbenchmarks_value_message", "validated_brti_observation"),
    "discovery/source": ("reader", "records"),
    "fair_value": ("MAX_SOURCE_RECEIPT_SKEW_MS",),
    "lab_plan": ("boundary",),
    "storage": ("is_terminal_settled_market_row", "normalized_terminal_market_result"),
}


def _text(package, module):
    return (package / f"{module}.py").read_bytes().replace(b"\r\n", b"\n").decode()


def _parts(text, names):
    """The exact source of a few top-level names. A renamed or missing one stops the worker instead of passing."""
    found = {}
    for node in ast.parse(text).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node]
        for target in targets:
            name = getattr(target, "id", None) or getattr(target, "name", None)
            if name in names:
                found[name] = ast.get_source_segment(text, node)
    return [found[name] for name in names]


def fingerprint(package=PACKAGE, settings=None, modules=MODULES):
    pieces = [json.dumps(settings or protocol(), sort_keys=True)]
    for module in modules:
        pieces += [module, _text(package, module)]
    for module, names in PARTS.items():
        pieces += [module, *names, *_parts(_text(package, module), names)]
    return hashlib.sha256(json.dumps(pieces).encode()).hexdigest()


RULES = fingerprint()
# Rules that a saved wallet may have started under. Each differs from the next only in recipes that were taken out. The
# others decide, fill and pay exactly as before, so their wallets go on.
EARLIER = ("d319a9d45329960f765b0ed32f0e25f34d9ccf4237878b9d3f5989a6c3780d1c",)
