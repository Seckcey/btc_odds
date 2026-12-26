"""Practice reports and the Fair test mailbox. Published files only, with no database, broker or recorder access."""

from __future__ import annotations

import hmac

from flask import Response, g, jsonify, request

from .analysts.routes import register as register_analysts
from .favorites.api import register as register_favorites
from .feed_quality import read_report
from .lab_plan import ALL as LAB_RECIPES, RUN_ID, read, request_test
from .value.recipes import KEYS as VALUE


def owner_token(config) -> bool:
    """Saving anything needs the page's own token as well as the sign-in cookie."""
    token = request.headers.get("X-Practice-CSRF", "")
    return bool(token and token.isascii() and (not config.auth_enabled or (
        g.auth_session and hmac.compare_digest(token, g.auth_session["csrf_token"]))))


def register(app, config, first="quiet/results.json") -> None:
    """The website reads the first accounts from the copy that recipe tests publish. The old pages read the original."""
    @app.get("/api/practice")
    def practice_results() -> Response:
        # The companion publishes an atomic, display-only summary. No broker or database access.
        try:
            data = (config.data_dir / first).read_bytes()
        except OSError:
            return jsonify({"mode": "practice", "accounts": [], "as_of": None})
        return Response(data, mimetype="application/json")

    @app.get("/api/practice/comparisons")
    def comparison_results() -> Response:
        # Only the aggregate report directory is mounted in the dashboard.
        try:
            data = (config.data_dir / "comparisons" / "results.json").read_bytes()
        except OSError:
            return jsonify({"mode": "practice", "accounts": [], "as_of": None})
        return Response(data, mimetype="application/json")

    @app.get("/api/practice/lab/<name>")
    @app.get("/api/practice/lab/<run>/<name>")
    def lab_report(name, run=None):
        folder = config.data_dir / "lab"
        if run is not None:
            if not RUN_ID.fullmatch(run):
                return jsonify(error="Unknown practice test."), 404
            folder = folder / run
            if name not in {*LAB_RECIPES, "scores", "slot1", "slot2", "slot3", "slot4"}:
                if not name.isascii() or not name.replace("_", "").isalnum():
                    return jsonify(error="Unknown practice test."), 404
                archive = read(folder / "scores.json") or {}
                if not any(r["key"] == name for r in archive.get("catalog", [])):
                    return jsonify(error="Unknown practice test."), 404
        elif name not in {"status", "recent"}:
            return jsonify(error="Unknown report."), 404
        try:
            return Response((folder / (name + ".json")).read_bytes(), mimetype="application/json")
        except OSError:
            return jsonify(error="Waiting for the practice lab."), 503

    @app.post("/api/practice/lab")
    def lab_start():
        if not owner_token(config):
            return jsonify(error="Refresh the page and sign in again."), 403
        if not request.is_json or not request.content_length or request.content_length > 4096:
            return jsonify(error="Send a small practice plan."), 400
        try:
            plan = request_test(config.data_dir / "lab-inbox", config.data_dir / "lab",
                                request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409
        except OSError:
            return jsonify(error="The lab is unavailable. Check the test list before retrying."), 503
        return jsonify(plan), 202

    @app.get("/api/practice/research")
    def research_brief() -> Response:
        # No DB access, submitted paths, raw data or write controls.
        try:
            data = (config.data_dir / "discovery" / "brief.json").read_bytes()
        except OSError:
            return jsonify(error="Waiting for the research report."), 503
        return Response(data, mimetype="application/json")

    @app.get("/api/practice/research/rounds")
    def research_rounds() -> Response:
        # One small summary written by the research service. No DB access, parameters, raw books, accounts or results.
        return jsonify(read_report(config.data_dir / "discovery" / "rounds.json"))

    # Two separate paper experiments. Published aggregates only, behind the same sign-in check.
    register_favorites(app, config)

    @app.get("/api/practice/value")
    @app.get("/api/practice/value/<key>")
    def value_results(key=None) -> Response:
        if key is not None and key != "now" and key not in VALUE:
            return jsonify(error="Unknown practice recipe."), 404
        name = "results.json" if key is None else "now.json" if key == "now" else f"recipes/{key}.json"
        try:
            return Response((config.data_dir / "value" / name).read_bytes(), mimetype="application/json")
        except OSError:
            return jsonify(error="Waiting for the first results."), 503

    # Owner-only switches and saved commentary. The dashboard never calls a provider.
    register_analysts(app, config)

    @app.get("/api/practice/maker")
    def maker_results() -> Response:
        try:
            data = (config.data_dir / "maker" / "results.json").read_bytes()
            response = Response(data, mimetype="application/json")
        except OSError:
            response = jsonify(mode="practice", rows=[], state="offline", as_of=None)
        response.cache_control.no_store = True
        return response
