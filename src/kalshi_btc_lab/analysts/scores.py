"""Descriptive comparisons. There is deliberately no blended score and no winner.

Rows are finished daily jobs with keys day, model, status, audit, latency_ms, config,
version, label, cost and unpriced. Pending, disabled and unconfigured jobs never arrive.
"""
from __future__ import annotations

from collections import Counter
from decimal import Decimal as D
from itertools import combinations
from statistics import mean, median

from .catalog import MODELS

ELIGIBLE = ("valid", "invalid", "failed", "late", "skipped")
ANSWERED = ("valid", "invalid")
WINDOW_DAYS = 30
MIN_PAIRS = 10
# Accuracy for an unscored morning joins the totals after a week. Sooner, a jump in one
# analyst's totals could show who wrote an answer that still waits for a blind score.
HOLD_DAYS = 7


def disclosed(day, labels, pending, ratings, reveals):
    """May the owner know who wrote each answer? Shared by the page and the score tables."""
    if pending:
        return False
    return day in reveals or len(labels) < 2 or all(label in ratings for label in labels)


def current_segment(rows):
    """Start a new score history when the model version or a material setting changes.

    Only an accepted reply proves a version. A failure cannot end an analyst's history.
    """
    segment, count, config, version = [], 1 if rows else 0, None, None
    for row in sorted(rows, key=lambda r: r["day"]):
        reported = row["version"] if row["status"] in ANSWERED else None
        changed = segment and (row["config"] and config and row["config"] != config or
                               reported and version and reported != version)
        if changed:
            segment, version = [], None
            count += 1
        config, version = row["config"] or config, reported or version
        segment.append(row)
    return segment, count


def quality(rows, ratings):
    answered = [r for r in rows if r["status"] in ANSWERED]
    audits = [r["audit"] for r in answered]
    scores = [ratings[r["label"]] for r in answered if r["label"] in ratings]
    return dict(
        answered=len(answered), valid=sum(r["status"] == "valid" for r in answered),
        references=sum(a["references"] for a in audits), correct=sum(a["correct"] for a in audits),
        verdicts=sum(a["verdict"] is True for a in audits), unsupported=sum(a["unsupported"] for a in audits),
        ratings=len(scores), usefulness=round(mean(scores), 1) if scores else None)


def reliability(rows):
    counts = Counter(r["status"] for r in rows)
    delays = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    return dict(scheduled=len(rows), valid=counts["valid"], rejected=counts["invalid"], failed=counts["failed"],
                late=counts["late"], skipped=counts["skipped"], template_days=len(rows) - counts["valid"],
                median_seconds=round(median(delays) / 1000, 1) if delays else None)


def spending(rows):
    known, valid = sum((r["cost"] for r in rows), D(0)), sum(r["status"] == "valid" for r in rows)
    unpriced = sum(r["unpriced"] for r in rows)
    return dict(known=str(known), unpriced=unpriced,
                per_valid=str((known / valid).quantize(D(".0001"))) if valid and not unpriced else None)


def compare(rows, enabled, ratings, blind=(), held=()):
    """Summarize the last 30 days. Quality pairs use only snapshots both analysts answered.

    Scores from `blind` days are left out until every author may be known. Accuracy leaves
    out `held` days for the same reason. Reliability and cost always count every day.
    """
    ratings = {r["label"]: ratings[r["label"]] for r in rows if r["label"] in ratings and r["day"] not in blind}
    grouped = {m: current_segment([r for r in rows if r["model"] == m]) for m in MODELS}
    models, answered = {}, {}
    for model, (segment, count) in grouped.items():
        open_rows = [r for r in segment if r["day"] not in held]
        answered[model] = {r["day"]: r for r in open_rows if r["status"] in ANSWERED}
        models[model] = dict(
            since=segment[0]["day"] if segment else None, histories=count,
            version=next((r["version"] for r in reversed(segment) if r["version"] and r["status"] in ANSWERED), None),
            quality=quality(open_rows, ratings), reliability=reliability(segment), cost=spending(segment))

    def shared(names):
        days = set.intersection(*(set(answered[m]) for m in names)) if names else set()
        result = dict(paired=len(days), enough=len(days) >= MIN_PAIRS, models={})
        # A usefulness average is comparable only when every analyst was scored that day.
        scored = [d for d in days if all(answered[m][d]["label"] in ratings for m in names)]
        for m in names:
            row = quality([answered[m][d] for d in days], {})
            row.update(ratings=len(scored), usefulness=round(mean(ratings[answered[m][d]["label"]] for d in scored), 1)
                       if scored else None)
            result["models"][m] = row
        return result
    return dict(days=WINDOW_DAYS, minimum=MIN_PAIRS, held=len({r["day"] for r in rows} & set(held)), models=models,
                pairs=[shared(list(pair)) for pair in combinations(MODELS, 2)],
                everyone=shared(enabled) if len(enabled) > 1 else None)


def ideas(proposals, reviews):
    """Credit every independent proposer of a reviewed recipe.

    Unreviewed drafts are counted only in total elsewhere, because a per-analyst count would
    name the author. Selection and testing need a protocol that does not exist yet.
    """
    owners = {}
    for p in proposals:
        owners.setdefault(p["recipe"], set()).add(p["model"])
    result = {}
    for model in MODELS:
        mine = [p for p in proposals if p["model"] == model and reviews.get(p["recipe"])]
        recipes = {p["recipe"] for p in mine}
        latest = [reviews[r][-1] for r in recipes]
        decisions = Counter(d["decision"] for d in latest)
        result[model] = dict(
            submitted=len(mine), distinct=len(recipes), only_here=sum(len(owners[r]) == 1 for r in recipes),
            approved=decisions["approve"], rejected=decisions["reject"], parked=decisions["park"],
            selected=None, tested=None,
            reasons=dict(Counter(d["reason"] for d in latest if d["decision"] == "reject")))
    return result
