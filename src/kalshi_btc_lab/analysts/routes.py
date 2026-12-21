"""Signed-in owner routes. This side has no provider client, credential, rate or ledger access.

Reads never save anything and never start a request. If a save was cut off, a read may let SQLite
roll the control log back to its last saved state. Writes touch only the owner's control log.
"""
from __future__ import annotations

from datetime import timedelta
import hmac
import re

from flask import g, jsonify, request

from ..time_utils import parse_utc, utc_now
from .catalog import DECISIONS, MODELS, REVIEW_REASONS, SUCCESSOR
from .control import ALL, Conflict, Control, ControlError
from .facts import Unavailable, load
from .scores import disclosed

ROUTE = "/api/practice/analysts"
FRESH = timedelta(seconds=100)
MAX_REPORT = 20_000_000
DAY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
STILL_OPEN = "Wait until every analyst has finished this morning."


def _load(path):
    try:
        return load(path, MAX_REPORT)
    except Unavailable:
        return None


def names_shown(report, ratings, reveals):
    """Names stay hidden while a call is open or two or more answers wait for a blind score."""
    labels = [e["label"] for e in report["entries"] if e["label"]]
    return disclosed(report["day"], labels, report["pending"], ratings, reveals)


def blind_day(report, ratings, reveals):
    """Strip identities on the server so an unscored answer cannot leak its author."""
    if report["pending"]:
        # The first answer to arrive would have a known author. Hold them all until the last call ends.
        return dict(report, named=False, entries=[
            dict(e, model=None, label=None, brief=None, version=None, state="Answer received" if e["status"] == "valid" else e["state"])
            for e in sorted(report["entries"], key=lambda e: e["name"])])
    shown = names_shown(report, ratings, reveals)
    answers, others = [], []
    # Random labels set the order, so position carries no hint.
    for entry in sorted(report["entries"], key=lambda e: e["label"] or ""):
        if not entry["label"]:
            others.append(entry)
            continue
        alias = f"Analyst {chr(65 + len(answers))}"
        entry = dict(entry, alias=alias, score=ratings.get(entry["label"]))
        if not shown:
            entry.update(model=None, name=alias, version=None)
        answers.append(entry)
    return dict(report, entries=answers + others, named=shown)


def blind_queue(queue, reviews):
    result = []
    for item in queue:
        history = reviews.get(item["recipe"], [])
        # The worker orders proposers by a random label. The exact arrival time is a clue, so it waits too.
        proposers = item["proposers"] if history else [
            dict(p, model=None, name="Name hidden until you decide", version=None, created=None) for p in item["proposers"]]
        result.append(dict(item, proposers=proposers, history=history, seen=history[-1]["id"] if history else 0,
                           decision=history[-1]["decision"] if history else None))
    return result


def overview(control, folder):
    state = control.state()
    reviews, _, _ = control.feedback()
    index = _load(folder / "index.json") or {}
    stamp = parse_utc(index.get("at"))
    online = bool(stamp and "models" in index and timedelta(seconds=-10) <= utc_now() - stamp < FRESH)
    running = state.on(ALL)
    rows = []
    for model in MODELS.values():
        known = index.get("models", {}).get(model.id)
        row = dict(known or dict(status="Unverified", note="The analyst worker has not reported yet", last=None,
                                 spent=None, unpriced=0, reserved=None, limit=None, estimate=None, basis=None))
        on = state.on(model.id)
        ready = online and running and on and row["status"] != "Setup needed"
        rows.append(dict(row, id=model.id, name=model.name, provider=model.provider, on=on,
                         next=index.get("next") if ready else None))
    keep = ("at", "state", "shadow", "setup", "private_days", "private_goal", "weekly", "month", "waiting", "limit",
            "committed", "days", "ideas", "ideas_waiting", "queue_left_out", "idea_run")
    scores = index.get("scores")
    # An upgrade leaves the revision alone, so a report about other analysts must be recognized by its roster.
    current = index.get("revision") == state.revision and set(index.get("models", {})) == set(MODELS)
    if scores and not current:
        # The group table names the analysts that were on. After either change it waits for the worker.
        scores = dict(scores, everyone=None)
    return dict({k: index.get(k) for k in keep}, online=online, revision=state.revision, running=running, models=rows,
                scores=scores, scores_current=current, next=index.get("next") if online else None,
                queue=blind_queue(index.get("queue", []), reviews), decisions=DECISIONS, reasons=REVIEW_REASONS)


def register(app, config):
    control, folder = Control(config.data_dir / "analysts-control", recover=True), config.data_dir / "analysts"

    def refuse(message, status):
        return jsonify(error=message), status

    def denied(writing=False):
        """Only the configured owner may use these routes. Disabled sign-in never opens them."""
        session = getattr(g, "auth_session", None)
        if not config.auth_enabled or not session or not hmac.compare_digest(
                str(session["username"]).encode(), config.dashboard_username.encode()):
            return refuse("Sign in as the practice owner to use the analysts.", 403)
        if writing:
            token = request.headers.get("X-Practice-CSRF", "")
            if not token.isascii() or not hmac.compare_digest(token, session["csrf_token"]):
                return refuse("Refresh the page and sign in again.", 403)
        return None

    def payload(**kinds):
        """Accept one small JSON object with exactly the expected fields."""
        if not request.is_json or not request.content_length or request.content_length > 2048:
            return None
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) != set(kinds) or any(type(data[k]) is not t for k, t in kinds.items()):
            return None
        return data

    def save(change):
        """Report success only after the log has committed."""
        try:
            change()
        except Conflict:
            return refuse("This changed in another window. Check the latest state and try again.", 409)
        except ControlError:
            return refuse("The change was not saved. The previous setting still applies.", 503)
        return jsonify(saved=True)

    @app.get(ROUTE)
    def analysts_overview():
        if refusal := denied():
            return refusal
        try:
            return jsonify(overview(control, folder))
        except ControlError:
            return refuse("The analyst settings could not be read.", 503)

    @app.get(ROUTE + "/day/<day>")
    def analysts_day(day):
        if refusal := denied():
            return refusal
        report = _load(folder / f"day-{day}.json") if DAY.fullmatch(day) else None
        if not report:
            return refuse("No briefing is saved for this day.", 404)
        try:
            _, ratings, reveals = control.feedback()
        except ControlError:
            return refuse("The analyst settings could not be read.", 503)
        return jsonify(blind_day(report, ratings, reveals))

    @app.post(ROUTE + "/switch")
    def analysts_switch():
        if refusal := denied(writing=True):
            return refusal
        data = payload(target=str, on=bool, revision=int)
        target = data["target"] if data else None
        if data and not data["on"] and target not in MODELS:
            # Off always saves, even from a page that still shows the replaced model. On needs the current page.
            target = SUCCESSOR.get(target, target)
        if not data or (target != ALL and target not in MODELS):
            return refuse("Choose one of the listed analysts.", 400)
        return save(lambda: control.switch(target, data["on"], data["revision"]))

    @app.post(ROUTE + "/rate")
    def analysts_rate():
        if refusal := denied(writing=True):
            return refusal
        data = payload(day=str, label=str, score=int)
        report = _load(folder / f"day-{data['day']}.json") if data and DAY.fullmatch(data["day"]) else None
        labels = [e["label"] for e in report["entries"] if e["label"]] if report else []
        if not data or data["label"] not in labels or not 1 <= data["score"] <= 5:
            return refuse("Choose a listed answer and a score from 1 to 5.", 400)
        if report["pending"]:
            return refuse(STILL_OPEN, 409)
        if len(labels) < 2:
            return refuse("A single answer cannot be scored without its name.", 409)
        return save(lambda: control.rate(data["day"], data["label"], data["score"]))

    @app.post(ROUTE + "/reveal")
    def analysts_reveal():
        if refusal := denied(writing=True):
            return refusal
        data = payload(day=str)
        report = _load(folder / f"day-{data['day']}.json") if data and DAY.fullmatch(data["day"]) else None
        if not report:
            return refuse("No briefing is saved for this day.", 400)
        if report["pending"]:
            return refuse(STILL_OPEN, 409)
        return save(lambda: control.reveal(data["day"]))

    @app.post(ROUTE + "/review")
    def analysts_review():
        if refusal := denied(writing=True):
            return refusal
        data = payload(recipe=str, decision=str, reason=str, seen=int)
        if not data or data["reason"] not in REVIEW_REASONS.get(data["decision"], {}):
            return refuse("Choose a decision and a matching reason.", 400)
        queue = (_load(folder / "index.json") or {}).get("queue", [])
        item = next((q for q in queue if q["recipe"] == data["recipe"]), None)
        if not item:
            return refuse("This draft is no longer listed.", 400)
        if data["decision"] == "approve" and item["extra"]:
            return refuse("The replay cannot test this draft. Park it for a new protocol or reject it.", 400)
        return save(lambda: control.review(data["recipe"], data["decision"], data["reason"], data["seen"]))
