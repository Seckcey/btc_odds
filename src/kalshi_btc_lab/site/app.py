"""Five pages: My tests, Compare, Games, Research and Settings. Signed-in readers only, and nothing here can trade."""
from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import re
import secrets

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_from_directory, url_for

from ..auth import LOGIN_CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, AuthManager, extract_client_ip
from ..config import LabConfig
from ..http_common import StrictFiniteJSONProvider, secure_headers
from ..practice_api import owner_token, register as register_practice
from ..recipe_tests import plan as rules
from ..storage import OperationalStore
from ..time_utils import utc_now
from . import everything, views, words
from .data import FIRST, RUN, Files
from .plain import plain

HERE = Path(__file__).resolve().parent
OLD_STATIC = HERE.parent / "static"
ICONS = {"favicon.ico", "favicon-32.png", "apple-touch-icon.png", "icon-192.png", "icon-512.png", "apex-mark.webp", "site.webmanifest"}
LOOK_COOKIE = "apex_paper_look"
NAV = (("tests", "/", "My tests"), ("compare", "/compare", "Compare"), ("games", "/games", "Games"),
       ("research", "/research", "Research"), ("settings", "/settings", "Settings"))


def fingerprint(folder):
    """A new name for the static files whenever one of them changes, so browsers can keep them for good."""
    digest = hashlib.sha256()
    for path in sorted(folder.iterdir()):
        digest.update(path.name.encode() + path.read_bytes())
    return digest.hexdigest()[:12]


def safe_next(value):
    """Only an address on this site. Anything else goes home."""
    if not value or len(value) > 300 or not re.fullmatch(r"/(?:[A-Za-z0-9_\-][A-Za-z0-9_\-/]*)?(?:\?[A-Za-z0-9_\-=&%.]*)?", value):
        return "/"
    return "/" if value.startswith(("/login", "/logout", "/api", "/static")) else value


def create_site(config: LabConfig, store: OperationalStore, *, proxy_normalized_by_server: bool = False) -> Flask:
    app = Flask(__name__, static_folder=None, template_folder="templates")
    app.json = StrictFiniteJSONProvider(app)
    app.jinja_env.trim_blocks = app.jinja_env.lstrip_blocks = True
    app.config["MAX_CONTENT_LENGTH"] = 16_384
    auth, files, clock = AuthManager(config, store), Files(config.data_dir), words.Clock(config.display_timezone)
    version = fingerprint(HERE / "static")
    view = views.Views(config, files, clock)
    app.extensions["paper"] = view

    app.jinja_env.filters.update(
        money=words.money, result=words.result, tone=words.tone, cents=words.cents, count=words.count, side=words.side,
        time=clock.time, day=clock.day, full=clock.full, ago=clock.ago, recipe=words.name, rule=words.rule, percent=words.percent,
        signed=lambda n: words.money(n, True), plain=plain)
    app.jinja_env.globals.update(asset=lambda name: f"/static/{version}/{name}", nav=NAV, words=words, zone=config.display_timezone)

    @app.context_processor
    def shared():
        session = getattr(g, "auth_session", None)
        look = request.cookies.get(LOOK_COOKIE)
        return dict(look=look if look in ("light", "dark") else "light", csrf=session["csrf_token"] if session else "open",
                    signed_in=session is not None, auth_enabled=config.auth_enabled)

    public = {"/healthz", "/login", "/favicon.ico"}

    @app.before_request
    def only_the_owner():
        g.auth_session = None
        if request.path in public or request.path.startswith("/static/"):
            return None
        if not config.auth_enabled:
            return None
        session = auth.verify_session(request.cookies.get(SESSION_COOKIE_NAME))
        if session is not None:
            g.auth_session = session
            return None
        if request.path.startswith("/api/"):
            return jsonify(error="authentication_required"), 401
        target = safe_next(request.full_path.rstrip("?")) if request.method == "GET" else "/"
        return redirect(url_for("login", next=target) if target != "/" else "/login")

    @app.after_request
    def protect(response):
        secure_headers(response, request)
        if request.path.startswith(f"/static/{version}/") and response.status_code in (200, 206, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    @app.errorhandler(404)
    @app.errorhandler(405)
    def missing(error):
        if request.path.startswith("/api/"):
            return jsonify(error="Nothing is here."), error.code
        return render_template("error.html", tab=None, title="That page isn't here",
                               text="The link may be old. Everything is on one of the five pages above."), error.code

    @app.errorhandler(500)
    def broken(_):
        if request.path.startswith("/api/"):
            return jsonify(error="Something went wrong. Try again in a minute."), 500
        return render_template("error.html", tab=None, title="This page could not be shown",
                               text="Your tests keep running. Try again in a minute."), 500

    # Files

    @app.get("/static/<mark>/<name>")
    def asset(mark, name):
        if mark != version:
            # A page left open across an update still finds its files.
            return redirect(f"/static/{version}/{name}") if (HERE / "static" / name).is_file() and "/" not in name else abort(404)
        return send_from_directory(HERE / "static", name)

    @app.get("/static/<name>")
    def icon(name):
        return send_from_directory(OLD_STATIC, name) if name in ICONS else abort(404)

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(OLD_STATIC, "favicon.ico", mimetype="image/x-icon")

    # Sign-in

    def login_page(message=None, status=200, target="/"):
        token = request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "") if status == 200 else ""
        if not re.fullmatch(r"[0-9a-f]{48}", token):
            token = secrets.token_hex(24)
        response = Response(render_template("login.html", message=message, token=token, next=target), status=status, mimetype="text/html")
        response.set_cookie(LOGIN_CSRF_COOKIE_NAME, token, httponly=True, secure=config.cookie_secure, samesite="Lax", max_age=900, path="/")
        return response

    @app.get("/login")
    def login():
        target = safe_next(request.args.get("next"))
        if not config.auth_enabled or auth.verify_session(request.cookies.get(SESSION_COOKIE_NAME)) is not None:
            return redirect(target)
        return login_page(target=target)

    @app.post("/login")
    def login_post():
        if not config.auth_enabled:
            return redirect("/")
        target = safe_next(request.form.get("next"))
        form, cookie = request.form.get("csrf_token", ""), request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "")
        if not form or not cookie or not hmac.compare_digest(form.encode(), cookie.encode()):
            return login_page("That took too long. Please sign in again.", 403, target)
        address = (request.remote_addr or "unknown") if proxy_normalized_by_server else extract_client_ip(
            request.remote_addr, request.headers.get("X-Forwarded-For"), config.trusted_proxy_count)
        ok, problem, session = auth.authenticate(username=request.form.get("username", ""), password=request.form.get("password", ""), client_ip=address)
        if not ok or session is None:
            if problem == "rate_limited":
                return login_page("Too many tries. Wait 15 minutes, then try again.", 429, target)
            return login_page("That username or password is not right.", 401, target)
        response = redirect(target)
        response.set_cookie(SESSION_COOKIE_NAME, session["raw_token"], httponly=True, secure=config.cookie_secure, samesite="Lax",
                            max_age=config.session_ttl_seconds, path="/")
        response.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return response

    @app.post("/logout")
    def logout():
        if config.auth_enabled:
            token = request.form.get("csrf_token", "")
            if not token or not hmac.compare_digest(token.encode(), g.auth_session["csrf_token"].encode()):
                return Response("Refresh the page and try again.", status=403, mimetype="text/plain")
            auth.revoke_session(request.cookies.get(SESSION_COOKIE_NAME))
        response = redirect("/login")
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return response

    @app.post("/look")
    def look():
        """Light or dark, remembered by this browser only."""
        choice = request.form.get("look")
        token = request.form.get("csrf_token", "")
        if choice not in ("light", "dark") or (config.auth_enabled and not hmac.compare_digest(token.encode(), g.auth_session["csrf_token"].encode())):
            return Response("Refresh the page and try again.", status=403, mimetype="text/plain")
        response = redirect(safe_next(request.form.get("back")), 303)
        response.set_cookie(LOOK_COOKIE, choice, httponly=True, secure=config.cookie_secure, samesite="Lax", max_age=31_536_000, path="/")
        return response

    # Pages

    @app.get("/")
    def tests():
        return render_template("tests.html", tab="tests", **view.tests())

    @app.get("/tests/new")
    def new_test():
        return render_template("test_new.html", tab="tests", **view.new_test(request.args.get("from"), request.args.get("recipe")))

    @app.get("/tests/<key>")
    def one_test(key):
        found = view.test(key, request.args.get("page", 1, type=int)) if RUN.fullmatch(key) else None
        return render_template("test.html", tab="tests", **found) if found else abort(404)

    @app.get("/compare")
    def compare():
        return render_template("compare.html", tab="compare", section="all", **view.compare(request.args.get("period", "day")))

    @app.get("/compare/everything")
    def every_recipe():
        sort, back = request.args.get("sort"), request.args.get("back") == "1"
        if sort not in everything.SORTS:
            sort, back = "return", False
        return render_template("everything.html", tab="compare", section="everything", address="/compare/everything", sort=sort, back=back,
                               columns=everything.COLUMNS, sorts=everything.SORTS, always=len(everything.ALL), **everything.listing(files, sort, back))

    @app.get("/compare/recipes/<key>")
    def recipe(key):
        found = view.recipe(key)
        return render_template("recipe.html", tab="compare", section="all", **found) if found else abort(404)

    @app.get("/compare/fair")
    def fair():
        return render_template("fair.html", tab="compare", section="fair", **view.fair(
            request.args.get("run"), request.args.get("period"), request.args.get("detail")))

    @app.get("/compare/favorites")
    def favorites():
        return render_template("favorites.html", tab="compare", section="favorites", **view.favorites(request.args.get("games", "new")))

    @app.get("/compare/favorites/<mode>/<key>")
    def favorite(mode, key):
        found = view.favorite(mode, key)
        return render_template("favorite.html", tab="compare", section="favorites", **found) if found else abort(404)

    @app.get("/compare/value")
    def value():
        return render_template("value.html", tab="compare", section="value", **view.value())

    @app.get("/compare/value/<key>")
    def value_recipe(key):
        found = view.value_recipe(key)
        return render_template("value_recipe.html", tab="compare", section="value", **found) if found else abort(404)

    @app.get("/compare/wait")
    def wait():
        return render_template("wait.html", tab="compare", section="wait", **view.wait())

    @app.get("/games")
    def games():
        return render_template("games.html", tab="games", **view.games())

    @app.get("/games/<ticker>")
    def one_game(ticker):
        found = view.one_game(ticker) if words.TICKER.fullmatch(ticker) else None
        return render_template("one_game.html", tab="games", **found) if found else abort(404)

    @app.get("/research")
    def research():
        return render_template("research.html", tab="research", **view.research(request.args))

    @app.get("/settings")
    def settings():
        return render_template("settings.html", tab="settings", **view.settings())

    @app.get("/round")
    def round_window():
        only = request.args.get("test", "")
        return render_template("round.html", tab=None, **view.panel(only if RUN.fullmatch(only) else None))

    # Data

    @app.get("/healthz")
    def healthz():
        """The website only. The recorder's health is on the Settings page, so a healthy site never hides a stopped recorder."""
        try:
            ok = store.ping()
        except Exception:
            ok = False
        return jsonify(ok=ok), 200 if ok else 503

    @app.get("/api/game")
    def game():
        return jsonify(view.live_game(request.args.get("since", 0, type=int), request.args.get("test")))

    def refused(error, status):
        return jsonify(error=str(error), field=getattr(error, "field", None)), status

    def body():
        return request.get_json(silent=True) if request.is_json and (request.content_length or 0) <= 4096 else None

    @app.post("/api/tests/preview")
    def preview():
        try:
            return jsonify(view.preview(rules.settings(body())))
        except rules.Refused as error:
            return refused(error, 400)

    @app.post("/api/tests")
    def start():
        if not owner_token(config):
            return refused("Refresh the page and sign in again.", 403)
        data = body()
        if not isinstance(data, dict) or "id" not in data:
            return refused("Some settings are missing. Refresh the page and try again.", 400)
        folder = config.data_dir / "recipe-tests"
        try:
            plan = rules.request_start(folder / "inbox", folder / "report", data["id"], {k: v for k, v in data.items() if k != "id"})
        except rules.Refused as error:
            return refused(error, 400)
        except rules.Busy as error:
            return refused(error, 409)
        except OSError:
            return refused("The test could not be saved. Check My tests before you try again.", 503)
        return jsonify(id=plan["id"], address=f"/tests/{plan['id']}"), 202

    @app.post("/api/tests/<key>/stop")
    def stop(key):
        if not owner_token(config):
            return refused("Refresh the page and sign in again.", 403)
        folder = config.data_dir / "recipe-tests"
        try:
            saved = rules.request_stop(folder / "inbox", folder / "report", key)
        except rules.Refused as error:
            return refused(error, 400)
        except rules.Busy as error:
            return refused(error, 409)
        except OSError:
            return refused("The stop could not be saved. Try again.", 503)
        return jsonify(end=saved["end"]), 202

    # The Fair test mailbox, favorites and analyst switches keep their addresses.
    register_practice(app, config, first=FIRST)
    app.extensions["paper_started"] = utc_now()
    return app
