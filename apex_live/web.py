"""Private dashboard, available through the operator's SSH tunnel only."""
from werkzeug.exceptions import HTTPException

from datetime import timedelta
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

from .desk import Desk
from .exchange import Review
from .login import HOME, PORT


def create_app(desk):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secrets.token_hex(32), MAX_CONTENT_LENGTH=32768,
                      SESSION_COOKIE_NAME="apex_live_owner", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Strict", PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
    origin = f"http://127.0.0.1:{PORT}"

    @app.before_request
    def protect():
        if request.host != f"127.0.0.1:{PORT}":
            abort(403)
        if request.method == "POST":
            if request.headers.get("Origin") != origin or not session.get("csrf"):
                abort(403)
            if not hmac.compare_digest(session["csrf"].encode(), request.form.get("csrf","").encode()):
                abort(403)
        if request.endpoint not in ("signin","static") and not session.get("owner"):
            return redirect("/signin") if request.method == "GET" else abort(403)

    @app.after_request
    def protect_response(resp):
        resp.headers.update({"Cache-Control":"no-store", "X-Frame-Options":"DENY",
                             "X-Content-Type-Options":"nosniff", "Referrer-Policy":"same-origin",
                             "Content-Security-Policy":"default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
        return resp

    @app.route("/signin", methods=["GET","POST"])
    def signin():
        session.setdefault("csrf", secrets.token_hex(24))
        if request.method == "POST":
            path = desk.home/"pairing"
            with desk.lock:
                if path.is_file():
                    when, digest = path.read_text().split()
                    value = sha256(request.form.get("code","").strip().encode()).hexdigest()
                    if 0 <= time.time()-int(when) <= 300 and hmac.compare_digest(value,digest):
                        path.unlink()
                        session.clear()
                        session.permanent = True
                        session.update(owner=True,csrf=secrets.token_hex(24))
                        return redirect("/")
            return render_template("desk.html",error="That code did not work. Reopen the launcher for a new code."),403
        return render_template("desk.html")

    @app.route("/", methods=["GET","POST"])
    def dashboard():
        if request.method == "POST":
            action = request.form.get("action")
            if action == "logout":
                session.clear()
                return redirect("/signin")
            try:
                if action == "connect":
                    desk.connect(request.form["key_id"].strip(),request.files["key_file"].read())
                elif action in ("refresh","start","stop","pause_buys","resume_sales","recheck","sync_close"):
                    if action == "start" and request.form.get("recipe") != "original":
                        abort(400)
                    desk.control(action, reference=request.form.get("reference"), receipt=request.form.get("receipt"))
                else:
                    abort(400)
            except HTTPException:
                raise
            except Review as exc:
                session["error"] = str(exc)
            except (KeyError,ValueError,OSError):
                session["error"] = "Could not read the key or verify the account. Check your key and file."
            except Exception:
                session["error"] = "Could not confirm this request. Check the status and your Kalshi account."
            return redirect("/",code=303)
        return render_template("desk.html", s=desk.view(), error=session.pop("error",None))

    return app


def main():
    os.umask(0o077)
    with (HOME/"desk.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        desk = Desk(HOME,Path("/prices/quote.json"))
        threading.Thread(target=desk.run,daemon=True).start()
        serve(create_app(desk), host="0.0.0.0", port=8000, max_request_body_size=32768)


if __name__ == "__main__":
    main()
