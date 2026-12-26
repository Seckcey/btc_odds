"""Private read-only endpoints. No access to the desk object or its trading client."""

from decimal import Decimal
from pathlib import Path
from threading import Lock

from flask import abort, request

from .astra_ask import UNAVAILABLE, context, query
from .astra_rounds import compare, format_value
from .astra_watch import FROM_DESK, read_latest, read, same_side
from .recipes import dollars


def cents(value, down=False):
    """Whole cents, as in the rest of the page. Free cash is rounded down."""
    amount = Decimal(value)
    if down and amount >= 0:
        return dollars(amount)
    amount = round(amount, 2)
    return f"{'-' if amount < 0 else ''}${abs(amount):,.2f}"


def panel(report, now=None):
    if not report:
        return dict(checked=None, issues=["Watch is offline. The last position data may be old."], notices=[], summary=None)
    f = report["frame"]
    now = report["checked"] if now is None else now
    issues = list(report["active"].values())
    summary = None
    if f and f["worker"] and not any(k.startswith("missing-") for k in report["active"]):
        held = [s["held"] for s in f["slots"] if s["held"]]
        together = same_side(f["slots"], now)
        summary = dict(
            cash=cents(f["cash"], down=True), net=cents(f["net"]), risk=cents(f["risk"]),
            reserved=cents(f["reserved"]), wins=f["wins"], trades=f["trades"],
            running=sum(s["running"] for s in f["slots"]), pending=sum(s["pending"] for s in f["slots"]),
            count=len(held), together=together, feeds=report["prices_ok"],
        )
        opening = f.get("rounds",{}).get("desk")
        if opening and now < f["market_ends"]:
            summary.update(previous=format_value("money",opening["previous"]),
                           gain=format_value("profit",opening["gain"]), opening=format_value("money",opening["start"]))
    return dict(checked=report["checked"], issues=issues, notices=report["notices"][:8], summary=summary)


def archive_reader(path):
    """Share a single read-only version across comparison requests for this desk."""
    lock = Lock()
    stamp, rows = None, ()

    def load():
        nonlocal stamp, rows
        with lock:
            try:
                info = path.stat()
            except OSError:
                stamp, rows = None, ()
                return rows
            version = (info.st_ino, info.st_mtime_ns, info.st_size)
            if version != stamp:
                saved = read(path)
                if not saved or not isinstance(saved.get("history"), list):
                    return ()
                rows = tuple(saved["history"])
                stamp = version
            return rows

    return load


def register_panel(app, directory):
    root = Path(directory)
    archive = archive_reader(root / "in/archive.json")

    @app.get("/api/astra/rounds")
    def round_comparison():
        try:
            data = read(root / "in/rounds.json")
            report, now = read_latest(root / "watch/report.json")
            f = report and report.get("frame")
            if not (f and f["worker"] and not any(k.startswith("missing-") for k in report["active"])
                    and data and 0 <= now - data["at"] <= FROM_DESK
                    and data["history"][-1]["close"] == f["market_ends"] and now < f["market_ends"]):
                return {"comparison": None}
            end = int(request.args.get("end",0))
            scope = request.args.get("scope","desk")
            if scope not in ("desk","market","1","2","3","4"):
                abort(400)
            current = data["history"][-1]
            if scope == "market" and end in (0,current["close"]) and (
                    not report["prices_ok"] or now-current["sampled"] > 3):
                for name in ("Bitcoin price","60s average","Above / below","Up ask","Down ask","Last BTC update"):
                    current["scopes"]["market"]["values"][name][1] = None
            # Only the current row is rewritten on each live tick. Completed
            # snapshots belong to the separate, bounded archive.
            history = data["history"]
            if data.get("archived"):
                history = [r for r in archive() if r["close"] < current["close"]] + [current]
            return {"comparison": compare(history,end,scope)}
        except (ValueError,KeyError,IndexError,TypeError,ArithmeticError):
            return {"comparison": None}

    @app.get("/api/astra/watch")
    def watch_status():
        try:
            report, now = read_latest(root / "watch/report.json")
            return panel(report,now)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return panel(None)

    @app.post("/api/astra/ask")
    def ask_astra():
        text = request.form.get("question", "").strip()
        if not 1 <= len(text) <= 320:
            abort(400)
        try:
            prior = context(request.form.get("topic", "help"), int(request.form.get("slot", 0)))
        except (TypeError, ValueError):
            abort(400)
        try:
            reply = query(root / "ask/astra.sock", text, prior)
            return {k: reply[k] for k in ("text", "context", "checked") if k in reply}
        except (OSError, ValueError, TypeError):
            return {"text": UNAVAILABLE}, 503
