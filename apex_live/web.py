"""One desk with separate private and optional Cloudflare sign-ins."""

from werkzeug.exceptions import HTTPException

from datetime import timedelta
from decimal import Decimal
import json
import re
from jinja2 import ChoiceLoader, DictLoader
import fcntl
from hashlib import sha256
import hmac
import os
from pathlib import Path
import secrets
import threading
import time

from flask import Flask, abort, redirect, render_template, request, session
from waitress import serve

from kalshi_btc_lab.site import words
from kalshi_btc_lab.value.words import IDEA
from kalshi_btc_lab.web import ROUND_TILE
from .desk import Desk, FeedUnavailable
from .recipes import FAVORITES, QUIET, RECIPES, VALUE, describe, dollars, least_cash, shares, sizing
from .exchange import Review
from .login import HOME, PORT
from .public_login import PublicLogin, HOST
from .picks import ago, begun, clock, day, halt, needs, recipe_picks, seconds, stands


# The same names as the Paper app, so a recipe is easy to find in both.
GROUPS = [("Cheap leaders", list(VALUE)), ("Five-minute favorites", list(FAVORITES)), ("When prices are calm", list(QUIET))]


def create_app(desk, *, astra_demo=None, astra_root=None, public=False):
    app = Flask(__name__)
    if astra_demo is not None and astra_root is not None:
        raise ValueError("Choose one desk mode")
    directory = astra_demo if astra_demo is not None else astra_root
    app.jinja_env.globals.update(astra_demo=astra_demo is not None, astra_enabled=directory is not None)
    app.config.update(
        SECRET_KEY=secrets.token_hex(32),
        MAX_CONTENT_LENGTH=32768,
        SESSION_COOKIE_NAME="apex_live_owner",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    public_login = PublicLogin(desk.home) if public else None
    app.jinja_env.globals.update(public=public)
    host = HOST if public else f"127.0.0.1:{PORT}"
    origin = f"https://{host}" if public else f"http://{host}"
    if public:
        app.config.update(SESSION_COOKIE_NAME="__Host-aplive", SESSION_COOKIE_SECURE=True,
                          SESSION_REFRESH_EACH_REQUEST=False)

    if directory is not None:
        from .astra_panel import register_panel
        register_panel(app, directory)

    @app.before_request
    def protect():
        if request.host != host:
            abort(403)
        if public and not request.is_secure:
            abort(403)
        if public and session.get("owner") and not public_login.active(session.get("owner")):
            session.clear()
        if request.method == "POST":
            if request.headers.get("Origin") != origin or not session.get("csrf"):
                abort(403)
            if not hmac.compare_digest(session["csrf"].encode(), request.form.get("csrf", "").encode()):
                abort(403)
        if request.endpoint not in ("signin", "static", "health") and not session.get("owner"):
            return redirect("/signin") if request.method == "GET" else abort(403)

    @app.after_request
    def protect_response(resp):
        resp.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
            }
        )
        return resp

    @app.route("/signin", methods=["GET", "POST"])
    def signin():
        session.setdefault("csrf", secrets.token_hex(24))
        if request.method == "POST":
            if public:
                owner = public_login.authenticate(request.form.get("username", ""), request.form.get("password", ""))
                if owner:
                    session.clear()
                    session.permanent = True
                    session.update(owner=owner, csrf=secrets.token_hex(24))
                    return redirect("/")
                return render_template("desk.html", error="Sign-in failed. Check your credentials or try again later."), 403
            path = desk.home / "pairing"
            with desk.lock:
                if path.is_file():
                    when, digest = path.read_text().split()
                    value = sha256(request.form.get("code", "").strip().encode()).hexdigest()
                    if 0 <= time.time() - int(when) <= 300 and hmac.compare_digest(value, digest):
                        path.unlink()
                        session.clear()
                        session.permanent = True
                        session.update(owner=True, csrf=secrets.token_hex(24))
                        return redirect("/")
            return render_template(
                "desk.html", error="That code did not work. Reopen the launcher for a new code."
            ), 403
        return render_template("desk.html")

    @app.get("/health")
    def health():
        ok = desk.worker_ok()
        return {"ok": ok}, 200 if ok else 503

    @app.get("/login")
    def login():
        return redirect("/signin")

    @app.get("/assets/<name>")
    def asset(name):
        if name not in ("round.css", "round.js"):
            abort(404)
        from flask import send_from_directory
        import kalshi_btc_lab

        return send_from_directory(Path(kalshi_btc_lab.__file__).parent / "static", name)

    def market_file(name):
        try:
            return json.loads((desk.feed.parent / name).read_bytes())
        except (OSError, ValueError):
            return {}

    @app.get("/api/current-round")
    def current_round():
        data = market_file("round.json")
        now = int(time.time() * 1000)
        if not data.get("market") or not 0 <= now - data["now"] < 5000 or now >= data["market"]["close"]:
            return {"market": None, "now": now}
        data["now"] = now
        since = request.args.get("since_ms", type=int)
        if since and data["market"]["open"] <= since <= now:
            data["points"] = [row for row in data["points"] if row[0] >= since - 30000]
        return data

    @app.get("/round")
    def popout():
        return render_template(
            "desk.html", standalone=True, round_zone="America/Los_Angeles",
            picks=recipe_picks(desk.view()), worker_ok=desk.worker_ok(),
        )

    app.jinja_loader = ChoiceLoader(
        [
            app.jinja_loader,
            DictLoader({"market.html": ROUND_TILE.replace('target="apex-round"', 'target="apex-live-round"')}),
        ]
    )

    def watch_alerts():
        """What only Watch can see. The desk checks its own slots itself, and sooner."""
        if astra_root is None:
            return []
        from .astra_watch import read_latest
        try:
            report, _ = read_latest(Path(astra_root) / "watch/report.json")
            active = report["active"] if report else {"source": "Astra Watch isn’t reporting. Its alerts may be missing."}
            return [text for key, text in active.items() if key in ("prices", "source") or key.startswith("missing-")]
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError):
            return ["Astra Watch isn’t reporting. Its alerts may be missing."]

    def money_field(key):
        value = request.form.get(key, "").strip()
        if not re.fullmatch(r"[0-9]{1,9}(?:[.][0-9]{1,2})?", value):
            raise Review("Enter a dollar amount with up to two decimal places.")
        return Decimal(value)

    @app.route("/", methods=["GET", "POST"])
    def dashboard():
        if request.method == "POST":
            action = request.form.get("action")
            if action == "logout":
                if public:
                    public_login.revoke(session["owner"])
                session.clear()
                return redirect("/signin")
            if public and action == "connect":
                abort(403)
            if astra_demo is not None:
                abort(403)
            try:
                if action == "connect":
                    key_id = request.form.get("key_id", "").strip()
                    upload = request.files.get("key_file")
                    pem = upload.read() if upload else b""
                    if not key_id or not pem:
                        raise Review("Enter the key ID and choose the private key file.")
                    desk.connect(key_id, pem)
                elif action in (
                    "refresh",
                    "start",
                    "stop",
                    "stop_all",
                    "keep_stopped",
                    "zero",
                    "pause_buys",
                    "resume_sales",
                    "recheck",
                    "sync_close",
                    "release",
                    "cap",
                ):
                    fields = request.form
                    slot = fields.get("slot", "1")
                    if slot not in ("1", "2", "3", "4"):
                        abort(400)
                    args = dict(
                        slot=int(slot), reference=fields.get("reference"), receipt=fields.get("receipt")
                    )
                    if action in ("start", "release", "resume_sales", "cap", "keep_stopped", "zero"):
                        if not fields.get("rev", "").isdigit():
                            abort(400)
                        args["revision"] = int(fields["rev"])
                    if action == "cap":
                        args["cap"] = money_field("cap") if fields.get("cap", "").strip() else None
                    if action == "start":
                        if fields.get("recipe") not in RECIPES or not fields.get("quantity", "").isdigit():
                            abort(400)
                        args.update(recipe=fields["recipe"], quantity=int(fields["quantity"]))
                        if "budget" not in fields and fields.get("remaining") != "yes":
                            abort(400)
                        if "budget" in fields:
                            args["budget"] = money_field("budget")
                    desk.control(action, **args)
                else:
                    abort(400)
            except HTTPException:
                raise
            except (Review, FeedUnavailable) as exc:
                session["error"] = str(exc)
            except (KeyError, ValueError, OSError):
                session["error"] = "Could not read the key or verify the account. Check your key and file."
            except Exception:
                session["error"] = "Could not confirm this request. Check the status and your Kalshi account."
            return redirect("/", code=303)
        if request.args.get("update") and astra_demo is None:
            desk.freshen()
        snapshot, now, worker_ok = desk.view(), desk.clock(), desk.worker_ok()
        picks = recipe_picks(snapshot)
        return render_template(
            "desk.html",
            s=snapshot,
            picks=picks,
            worker_ok=worker_ok,
            needs=needs(snapshot, picks, worker_ok, now, watch_alerts()),
            now=now,
            # The page asks again after a minute. Later than this, that did not work or the page was just opened.
            balance_old=(seconds(snapshot["balance_at"], now) or 0) > 90,
            ago=ago,
            begun=begun,
            clock=clock,
            day=day,
            dollars=dollars,
            halt=halt,
            stands=stands,
            error=None if request.args.get("update") else session.pop("error", None),
            recipes=RECIPES,
            groups=GROUPS,
            quiet=QUIET,
            idea=IDEA,
            recipe_name=words.name,
            describe=describe,
            shares=shares,
            least={key: least_cash(key) for key in VALUE},
            sizing=sizing,
            scores=market_file("scores.json"),
            round_zone="America/Los_Angeles",
            standalone=False,
        )

    return app


def run_worker(desk):
    """If recovery itself fails, let Compose restart with the durable ledger."""
    try:
        desk.run()
    finally:
        # A silently dead daemon would leave positions without automatic exits.
        # Do not log exception text. The last committed order ID owns recovery.
        try:
            os.write(2, b"Apex Live order worker stopped unexpectedly. Restarting.\n")
        finally:
            os._exit(1)


def main():
    os.umask(0o077)
    with (HOME / "desk.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        desk = Desk(HOME, Path("/prices/quote.json"))
        desk.worker = threading.Thread(target=run_worker, args=(desk,), daemon=True)
        desk.worker.start()
        root = Path("/astra") if os.environ.get("APEX_ASTRA") == "1" else None
        if root is not None:
            from .astra_publisher import publish
            threading.Thread(target=publish, args=(desk,root), name="astra-publisher",daemon=True).start()
        if os.environ.get("APEX_PUBLIC") == "1":
            remote = create_app(desk, astra_root=root, public=True)
            threading.Thread(target=serve, args=(remote,), daemon=True, name="public-desk",
                             kwargs=dict(host="0.0.0.0", port=8001, max_request_body_size=32768,
                                         trusted_proxy="*", trusted_proxy_headers={"x-forwarded-proto"})).start()
        serve(create_app(desk,astra_root=root), host="0.0.0.0", port=8000, max_request_body_size=32768)


if __name__ == "__main__":
    main()
