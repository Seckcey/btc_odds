"""Operator settings, credentials and rates. Mounted in the analyst worker only.

Anything missing or malformed blocks the affected connection. Nothing is guessed.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal as D, InvalidOperation, ROUND_UP
import json
import os
from pathlib import Path
import re
import stat

from .catalog import MODELS, RETIRED, seat
from .providers import is_release

KEY_FILES = {"openai": "openai.key", "anthropic": "anthropic.key", "google": "google.key"}
REASONING = ("low", "medium", "high")
RATES = ("input_usd_per_million", "output_usd_per_million")


@dataclass(frozen=True)
class Workload:
    """Illustrative 30-day use from the approved design. Calls include a 25% retry allowance."""
    calls: D
    tokens: dict
    enough: int  # Comparable answers needed before real use replaces the illustration.


WORKLOADS = {
    "daily": Workload(D("37.5"), dict(input=6000, cached=0, cache_write=0, output=900), 5),
    "ideas": Workload(D("5"), dict(input=12_000, cached=0, cache_write=0, output=2500), 3),
}


@dataclass(frozen=True)
class Connection:
    model: str
    problem: str | None = "Setup files are not available"
    rates: dict = field(default_factory=dict)
    limit: D | None = None
    reasoning: str | None = None
    versions: tuple = ()
    verified_on: str | None = None

    def cost(self, usage):
        """Price one request. Return None when a billable category has no known rate."""
        if not self.rates or usage is None or usage["cache_write"]:
            return None
        cached = self.rates.get("cached_input_usd_per_million", self.rates["input_usd_per_million"])
        total = (usage["input"] * self.rates["input_usd_per_million"] + usage["cached"] * cached +
                 usage["output"] * self.rates["output_usd_per_million"]) / 1_000_000
        return total.quantize(D(".000001"), ROUND_UP)

    def reserve(self, size, max_output):
        """The most one request should cost. A token covers at least one byte of the request.

        Input uses the higher of its two rates, because a cached rate can exceed the ordinary one.
        """
        if not self.rates:
            return None
        dearest = max(self.rates["input_usd_per_million"], self.rates.get("cached_input_usd_per_million", D(0)))
        total = ((size + 1000) * dearest + max_output * self.rates["output_usd_per_million"]) / 1_000_000
        return total.quantize(D(".000001"), ROUND_UP)


@dataclass(frozen=True)
class Provision:
    connections: dict
    folder: Path
    error: str | None = None
    shadow: bool = True
    weekly: bool = False
    hour: int = 7
    minute: int = 5
    first: bool = False  # Lets a ledger without any run start once before its regular schedule.
    max_output: int = 6000
    limit: D | None = None

    def key(self, model):
        return secret(self.folder / KEY_FILES[MODELS[model].provider])

    def problem(self, model):
        connection = self.connections[model]
        if connection.problem:
            return connection.problem
        return None if self.key(model) else "The provider credential is missing or its file permissions are too open"


def _private(path, limit):
    """Read a small regular file that no other user can access. Never follow a link or wait on a pipe."""
    handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise OSError("Loose permissions")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise OSError("Too large")
    return raw


def secret(path):
    try:
        value = _private(path, 4096).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value if re.fullmatch(r"[!-~]{16,512}", value) else None


def _amount(value, top):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6})?", value):
        raise ValueError("Use a quoted decimal amount")
    amount = D(value)
    if not 0 < amount <= top:
        raise ValueError("Amount out of range")
    return amount


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Whole number out of range")
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError("Use true or false")
    return value


def _connection(model, raw):
    if raw is None:
        return Connection(model, "This connection is not configured")
    allowed = {"approved", "verified_on", *RATES, "cached_input_usd_per_million", "monthly_limit_usd",
               "reasoning", "accepted_versions"}
    try:
        if not isinstance(raw, dict) or not set(raw) <= allowed:
            raise ValueError("Unknown setting")
        if raw.get("approved") is not True:
            return Connection(model, "Runtime access and data sharing are not approved")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.get("verified_on") or "", re.ASCII):
            return Connection(model, "The rates have no verification date")
        date.fromisoformat(raw["verified_on"])
        if any(k not in raw for k in (*RATES, "monthly_limit_usd")):
            return Connection(model, "Rates or a spending limit are missing")
        rates = {k: _amount(raw[k], 10_000) for k in (*RATES, "cached_input_usd_per_million") if k in raw}
        reasoning = raw.get("reasoning")
        versions = raw.get("accepted_versions", [])
        if reasoning is not None and reasoning not in REASONING:
            raise ValueError("Unknown reasoning setting")
        # An accepted version is a release tag on this exact ID. It can never name another analyst.
        if not isinstance(versions, list) or not all(isinstance(v, str) and is_release(model, v) for v in versions):
            raise ValueError("Unknown version")
        return Connection(model, None, rates, _amount(raw["monthly_limit_usd"], 100_000), reasoning,
                          tuple(versions), raw["verified_on"])
    except (ValueError, TypeError, InvalidOperation):
        return Connection(model, "The connection settings contain a mistake")


def _seated(model, models):
    """Read one analyst's block. A file from before an upgrade may still hold it under the replaced ID.

    The approval, rates, limit and reasoning carry over. Accepted versions name releases of the
    old model, so they are checked against that model and then dropped.
    """
    found = [name for name in seat(model) if name in models]
    if len(found) > 1:
        return Connection(model, f"The settings list both {MODELS[model].name} and a model it replaced. Keep only {model}")
    if not found or found[0] == model:
        return _connection(model, models.get(model))
    return replace(_connection(found[0], models[found[0]]), model=model, versions=())


def load(folder):
    folder = Path(folder)

    def closed(reason):
        return Provision({m: Connection(m, reason) for m in MODELS}, folder, reason)
    try:
        raw = json.loads(_private(folder / "settings.json", 65_536))
    except OSError:
        return closed("Setup files are not available")
    except (ValueError, RecursionError):
        return closed("The settings file contains a mistake")
    try:
        if not isinstance(raw, dict) or not set(raw) <= {"version", "shadow", "weekly_ideas", "hour_pacific", "minute",
                                                         "first_on_connection", "max_output_tokens", "monthly_limit_usd", "models"}:
            raise ValueError("Unknown setting")
        models = raw["models"]
        if (type(raw["version"]) is not int or raw["version"] != 1 or not isinstance(models, dict) or
                not set(models) <= {*MODELS, *RETIRED}):
            raise ValueError("Unknown model or version")
        return Provision(
            {m: _seated(m, models) for m in MODELS}, folder, None,
            shadow=_flag(raw.get("shadow", True)), weekly=_flag(raw.get("weekly_ideas", False)),
            hour=_integer(raw.get("hour_pacific", 7), 4, 11), minute=_integer(raw.get("minute", 5), 0, 59),
            first=_flag(raw.get("first_on_connection", False)),
            max_output=_integer(raw.get("max_output_tokens", 6000), 1000, 16_000),
            limit=_amount(raw["monthly_limit_usd"], 100_000))
    except (KeyError, ValueError, TypeError):
        return closed("The settings file contains a mistake")
