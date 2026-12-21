"""Turn the published summary into one frozen sheet of numbers and codes.

Nothing textual from the summary crosses this boundary. Unknown text is counted or
refused, never forwarded. Balances, market names and recipe names are left out.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D, InvalidOperation, ROUND_HALF_UP
import json
import re

from ..discovery.design import BASE, digest
from ..time_utils import parse_utc, utc_iso
from .catalog import ENGINE_VERDICTS, FIELDS, PHASES

SCHEMA = "facts-1"
MAX_AGE = timedelta(minutes=30)
MAX_BYTES = 5_000_000
MARKETS = 96  # The reader checks always cover this many scheduled rounds.
UNAVAILABLE = {
    "missing": "The practice summary was not available",
    "stale": "The practice summary was not from the last 30 minutes",
    "schema": "The practice summary had an unexpected format",
    "readers": "Waiting for both readers to finish the latest round",
    # The worker cannot tell these apart after a restart, so the wording covers both.
    "offline": "The analyst worker was not running or could not read its switches and settings in the scheduled window",
}


class Unavailable(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _refuse(token):
    raise ValueError("Non-finite number")


def load(path, limit=MAX_BYTES):
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError:
        raise Unavailable("missing") from None
    try:
        data = json.loads(raw, parse_constant=_refuse) if len(raw) <= limit else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise Unavailable("schema")
    return data


def whole(value):
    if type(value) is not int or not 0 <= value <= 10**9:
        raise Unavailable("schema")
    return value


def dollars(value):
    if type(value) not in (str, int, float) or len(str(value)) > 60:
        raise Unavailable("schema")
    try:
        amount = D(str(value))
        if not amount.is_finite() or abs(amount) > 10**9:
            raise Unavailable("schema")
        # Adding zero removes a negative zero after rounding.
        return format(amount.quantize(D(".01"), ROUND_HALF_UP) + 0, ".2f")
    except InvalidOperation:
        raise Unavailable("schema") from None


def reader_flags(reasons):
    """Map fixed reader messages to counters. Unknown wording never leaves this function."""
    kinds = {" missing": "missing", " partial": "partial", " gap": "gap", " pause ≥5s": "pause", " no samples": None}
    totals = dict.fromkeys(("missing", "partial", "gap", "pause", "first_reader", "second_reader"), 0)
    for text, raw in reasons.items():
        n = whole(raw)
        if text == "Missing or ambiguous market":
            totals["missing"] += n
            continue
        for prefix, reader in (("quiet", "first_reader"), ("trials", "second_reader")):
            suffix = text[len(prefix):]
            if text.startswith(prefix) and suffix in kinds:
                totals[reader] += n
                if kinds[suffix]:
                    totals[kinds[suffix]] += n
    return totals


def verdict(text):
    if text not in ENGINE_VERDICTS:
        raise Unavailable("schema")
    return ENGINE_VERDICTS[text]


def _reader_checks(quality):
    """Refuse counts that no set of 96 rounds could produce."""
    count, clean, shared, delayed = (whole(quality[k]) for k in ("count", "clean", "shared", "delayed"))
    lost = count - clean
    reasons = [whole(n) for n in quality["reasons"].values()]
    # A round is clean only without a reason, and each reason appears at most once per round.
    if (count != MARKETS or lost < 0 or shared > lost or delayed > count or
            any(n > lost for n in reasons) or sum(reasons) < lost):
        raise Unavailable("schema")
    return {"quality.clean": (clean, count), "quality.shared": (shared, count), "quality.delayed": (delayed, count)}


def _collect(quality, research):
    """Return each known field as (value, denominator). Missing evidence stays absent."""
    out = _reader_checks(quality)
    for key, n in reader_flags(quality["reasons"]).items():
        out["quality." + key] = n, None

    processed, usable = map(whole, research["day"])
    out["day.processed"] = processed, None
    out["day.usable"] = usable, processed
    if research.get("daily_net") is not None:
        out["day.net"] = dollars(research["daily_net"]), None
    if research.get("target") is not None:
        out["study.progress"] = whole(research["count"]), whole(research["target"])
    out["study.backlog"] = whole(research["backlog"]), None
    out["study.usable"] = whole(research["usable"]), whole(research["processed"])
    out["study.late"] = whole(research["late"]), whole(research["diagnosed"])

    past = research.get("holdout_results")
    if past:
        out["history.clean"] = whole(past["clean"]), whole(past["rounds"])
        if past.get("arms"):
            out["history.delta"] = dollars(past["delta"]), None
    new = research.get("forward_results")
    if new:
        clean = whole(new["clean"])
        out["forward.rounds"] = whole(new["rounds"]), whole(new["target"])
        out["forward.clean"] = clean, whole(new["rounds"])
        if new.get("arms"):
            mine, fixed, stress = (new["arms"].get(k) for k in ("100", "benchmark", "stress"))
            for key, arm, field in (("net", mine, "net"), ("benchmark_net", fixed, "net"),
                                    ("fees", mine, "fees"), ("drawdown", mine, "drawdown")):
                out["forward." + key] = dollars(arm[field]), None
            out["forward.delta"] = dollars(new["delta"]), None
            out["forward.buys"] = whole(mine["trades"]), None
            out["forward.benchmark_buys"] = whole(fixed["trades"]), None
            out["forward.stress_observed"] = whole(stress["observed"]) if stress else 0, clean
            if stress:
                out["forward.stress_net"] = dollars(stress["net"]), None
    total = out["study.usable"][1]
    if (any(of is not None and value > of for value, of in out.values()) or
            processed > total or out["study.late"][1] > total):
        raise Unavailable("schema")
    return out


def _stamps(summary, now):
    """Return the times of the figures and of the reader checks after checking that both are current."""
    published, computed, period = (parse_utc(summary[k]) for k in ("at", "computed_at", "period"))
    if not published or not computed or not period:
        raise Unavailable("schema")
    for stamp in (published, computed, period):
        if not timedelta(minutes=-2) <= now - stamp <= MAX_AGE:
            raise Unavailable("stale")
    # Reader checks end on a past quarter hour, so they can never be newer than the figures.
    if period > computed:
        raise Unavailable("schema")
    return computed, period


def expires(sheet):
    """No request may leave after any part of its sheet is more than 30 minutes old."""
    return min(parse_utc(sheet["cutoff"]), parse_utc(sheet["quality_through"])) + MAX_AGE


def freeze(summary, now, previous=None):
    """Build the sheet every enabled analyst receives. `previous` is the last frozen sheet."""
    if not summary.get("research") or not summary.get("quality"):
        raise Unavailable("missing")
    try:
        computed, period = _stamps(summary, now)
        quality, research = summary["quality"], summary["research"]
        values = _collect(quality, research)
        protocol = research["version"]
        if research["phase"] not in PHASES or not re.fullmatch(r"[a-f0-9]{12}", protocol):
            raise Unavailable("schema")
        study = whole(research["id"])
        forward = research.get("forward_results")
        # A study that just ended is still the current one, so it is not a previous result yet.
        finished = [old for old in research["completed"] if whole(old["id"]) < study]
        # Only compare like with like. A new study or stage restarts its own counts.
        before = {}
        if previous:
            same_study = (previous["study"], previous["protocol"]) == (study, protocol)
            same_stage = same_study and previous["phase"] == research["phase"]
            for f in previous["facts"]:
                comparable = (f["window"] == "latest_96_markets" or
                              (same_stage if f["window"] == "current_stage" else same_study))
                if comparable:
                    before[f["id"]] = f["value"]
        rows = []
        for key, (value, of) in values.items():
            field = FIELDS[key]
            rows.append(dict(id=key, window=field.window, arm=field.arm, comparator=field.comparator,
                             unit=field.unit, value=value, of=of, previous=before.get(key)))
        return dict(
            schema=SCHEMA, cutoff=utc_iso(computed), quality_through=utc_iso(period),
            study=study, protocol=protocol, phase=research["phase"],
            verdict=verdict(forward["verdict"]) if forward else "none_yet",
            last_finished=verdict(finished[0]["verdict"]) if finished else None,
            compared_with=previous["cutoff"] if previous else None, facts=rows)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        raise Unavailable("schema") from None


def awaiting_readers(summary):
    quality = summary.get("quality")
    return isinstance(quality, dict) and bool(quality.get("awaiting_readers"))


def known_plans(summary, canonical):
    """Identify recipes the statistics engine already holds. `canonical` returns a recipe ID."""
    research = summary.get("research") or {}
    plans = [("The fixed benchmark", BASE), ("The current challenger", research.get("plan"))]
    plans += [("A finished study", old.get("plan")) for old in research.get("completed", []) if isinstance(old, dict)]
    found = {}
    for label, plan in plans:
        try:
            found.setdefault(canonical(plan), label)
        except (KeyError, TypeError, ValueError):
            continue
    return found


def numbers(sheet):
    """Comparable values for the claim rules, with each denominator under "of:" and the fact ID."""
    out = {f["id"]: D(f["value"]) if f["unit"] == "usd" else f["value"] for f in sheet["facts"]}
    return out | {"of:" + f["id"]: f["of"] for f in sheet["facts"] if f["of"] is not None}


def direction(fact):
    if fact["previous"] is None:
        return "new"
    old, new = D(fact["previous"]), D(fact["value"])
    return "same" if new == old else "up" if new > old else "down"


__all__ = ["SCHEMA", "UNAVAILABLE", "Unavailable", "awaiting_readers", "digest", "direction", "dollars",
           "expires", "freeze", "known_plans", "load", "numbers", "whole"]
