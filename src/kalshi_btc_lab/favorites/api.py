"""Read-only dashboard data. No ledger, collector or control access, and no combined total of the two experiments."""
from __future__ import annotations

from datetime import timedelta
import json

from flask import Response, jsonify

from ..time_utils import parse_utc, utc_now
from . import evidence
from .recipes import KEYS, REASONS, RECIPES, protocol

ROUTE = "/api/practice/favorites"
MODES = ("history", "forward")
FRESH = timedelta(seconds=100)
MAX_REPORT = 2_000_000
# Below this many settled games the page and the evidence pack never call a combination ranked. A display rule only.
MINIMUM = 30


def _refuse(token):
    raise ValueError("Non-finite number")


def load(path):
    """One bounded report file, or None. A damaged file reads as missing."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_REPORT + 1)
        data = json.loads(raw, parse_constant=_refuse) if len(raw) <= MAX_REPORT else None
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def overview(folder, now):
    """Both experiments side by side. Rows hold aggregates only, without a market ticker or an account."""
    result = dict(mode="paper", protocol=protocol(), reasons=REASONS, minimum=MINIMUM,
                  recipes=[dict(key=r.key, name=r.name, gap=r.gap, percent=r.percent) for r in RECIPES])
    for mode in MODES:
        report = load(folder / f"{mode}.json")
        stamp = parse_utc(report.get("at")) if report else None
        result[mode] = dict(report, online=bool(stamp and -timedelta(seconds=10) <= now - stamp < FRESH)) if report else None
    return result


def register(app, config):
    folder = config.data_dir / "favorites"
    waiting = "Waiting for the first results."

    @app.get(ROUTE)
    def favorites_overview():
        return jsonify(overview(folder, utc_now()))

    @app.get(ROUTE + "/evidence")
    def favorites_evidence():
        # Text for the owner to hand over. Building it contacts no provider.
        now = utc_now()
        data = overview(folder, now)
        if not any(data[mode] for mode in MODES):
            return jsonify(error=waiting), 503
        return Response(evidence.text(data, now), mimetype="text/plain", headers={
            "Content-Disposition": 'attachment; filename="five-minute-favorites-evidence.txt"'})

    @app.get(ROUTE + "/<mode>/<key>")
    def favorites_detail(mode, key):
        if mode not in MODES or key not in KEYS:
            return jsonify(error="Unknown practice recipe."), 404
        data = load(folder / mode / f"{key}.json")
        if data is None:
            return jsonify(error=waiting), 503
        return jsonify(data)
