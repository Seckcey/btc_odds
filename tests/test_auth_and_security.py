"""Security and authentication verification tests (fail-closed config, CSRF, rate limit, CSP, sessions)."""

from pathlib import Path
import re
import secrets

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.auth import SESSION_COOKIE_NAME, extract_client_ip, hash_password
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.web import create_app


def _make_auth_app(tmp_path: Path):
    pw_hash = hash_password("correct-horse-battery-staple-99")
    secret = secrets.token_hex(32)
    cfg = LabConfig(
        data_dir=tmp_path / "data",
        research_dir=None,
        auth_enabled=True,
        dashboard_username="admin",
        dashboard_password_hash=pw_hash,
        dashboard_session_secret=secret,
        cookie_secure=False,
        trusted_proxy_count=1,
    )
    cfg.ensure_directories()
    store = OperationalStore(cfg.db_path)
    raw = RawEventWriter(cfg.raw_dir, "auth-test")
    analytics = ParquetAnalytics(cfg.parquet_dir)
    collector = PublicRestCollector(
        config=cfg,
        store=store,
        raw_writer=raw,
        parquet_analytics=analytics,
        session_id="auth-test",
    )
    collector.running = True
    collector.active_ticker = "KXBTC15M-26DEC011800-00"
    app = create_app(config=cfg, store=store, parquet_analytics=analytics, collector=collector)
    return cfg, store, app


def _extract_csrf(html_bytes: bytes) -> str:
    m = re.search(rb'name="csrf_token"\s+value="([a-f0-9]+)"', html_bytes)
    assert m is not None
    return m.group(1).decode("ascii")


def test_fail_closed_auth_config() -> None:
    with pytest.raises(ValueError):
        LabConfig(auth_enabled=True, dashboard_password_hash=None, dashboard_session_secret="a" * 32)
    with pytest.raises(ValueError):
        LabConfig(auth_enabled=True, dashboard_password_hash=hash_password("very-long-password-123"), dashboard_session_secret="short")
    with pytest.raises(ValueError):
        hash_password("too-short")


def test_trusted_proxy_ip_extraction() -> None:
    assert extract_client_ip("127.0.0.1", "9.9.9.9, 1.2.3.4", trusted_proxy_count=0) == "127.0.0.1"
    assert extract_client_ip("172.18.0.2", "9.9.9.9, 1.2.3.4", trusted_proxy_count=1) == "1.2.3.4"


def test_auth_gating_csrf_session_revocation_and_security_headers(tmp_path: Path) -> None:
    cfg, store, app = _make_auth_app(tmp_path)
    try:
        client = app.test_client()

        # Unauthenticated requests are gated and /healthz leaks zero internal telemetry
        r_home = client.get("/")
        assert r_home.status_code == 302
        assert r_home.headers["Location"].endswith("/login")

        r_api = client.get("/api/status")
        assert r_api.status_code == 401
        assert r_api.get_json() == {"error": "authentication_required"}
        assert client.get("/api/walk-forward").status_code == 401
        assert client.get("/api/replay-summary").status_code == 401

        r_health = client.get("/healthz")
        assert r_health.status_code == 200
        assert r_health.get_json() == {"ok": True}

        # Unauthenticated /healthz must stay O(1) via ping() and never call get_db_stats()
        orig_stats = store.get_db_stats
        def _forbid_stats() -> dict:
            raise AssertionError("unauthenticated /healthz must not run get_db_stats()")
        store.get_db_stats = _forbid_stats  # type: ignore[method-assign]
        try:
            assert client.get("/healthz").status_code == 200
        finally:
            store.get_db_stats = orig_stats  # type: ignore[method-assign]

        # Security headers + strict CSP (no unsafe-inline)
        csp = r_home.headers.get("Content-Security-Policy", "")
        assert "'unsafe-inline'" not in csp
        assert "script-src 'self'" in csp
        assert r_home.headers.get("X-Frame-Options") == "DENY"
        assert r_home.headers.get("X-Content-Type-Options") == "nosniff"
        assert r_home.headers.get("Cache-Control") == "no-store"

        # CSRF protection on /login
        r_login_get = client.get("/login")
        assert r_login_get.status_code == 200
        csrf = _extract_csrf(r_login_get.data)
        bad_csrf = client.post("/login", data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": "tampered"})
        assert bad_csrf.status_code == 403
        csrf = _extract_csrf(bad_csrf.data)

        # Valid login issues HttpOnly SameSite=Lax cookie and unlocks dashboard & API
        r_ok = client.post(
            "/login",
            data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf},
        )
        assert r_ok.status_code == 302
        set_cookie = r_ok.headers.get("Set-Cookie", "")
        assert "HttpOnly" in set_cookie
        assert "SameSite=Lax" in set_cookie

        session_cookie = client.get_cookie(SESSION_COOKIE_NAME)
        assert session_cookie is not None
        old_cookie_val = session_cookie.value

        dash = client.get("/")
        assert dash.status_code == 200
        assert "DASHBOARD_PASSWORD_HASH" not in dash.get_data(as_text=True)
        logout_csrf = _extract_csrf(dash.data)

        status_ok = client.get("/api/status")
        assert status_ok.status_code == 200
        s_json = status_ok.get_json()
        assert "dashboard_password_hash" not in s_json["config"]
        assert "dashboard_session_secret" not in s_json["config"]

        # Logout requires valid session CSRF and revokes token in SQLite
        bad_logout = client.post("/logout", data={"csrf_token": "wrong"})
        assert bad_logout.status_code == 403

        good_logout = client.post("/logout", data={"csrf_token": logout_csrf})
        assert good_logout.status_code == 302

        # Replaying old session cookie after logout must fail
        client.set_cookie(SESSION_COOKIE_NAME, old_cookie_val)
        assert client.get("/api/status").status_code == 401
    finally:
        store.close()


def test_login_brute_force_rate_limit(tmp_path: Path) -> None:
    cfg, store, app = _make_auth_app(tmp_path)
    try:
        client = app.test_client()
        for attempt in range(8):
            r_get = client.get("/login")
            csrf = _extract_csrf(r_get.data)
            res = client.post(
                "/login",
                data={"username": "admin", "password": f"wrong-password-{attempt}", "csrf_token": csrf},
                headers={"X-Forwarded-For": "203.0.113.55"},
            )
            assert res.status_code == 401

        # 9th attempt is rate limited (429) even with the CORRECT password
        r_get = client.get("/login")
        csrf = _extract_csrf(r_get.data)
        res_locked = client.post(
            "/login",
            data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf},
            headers={"X-Forwarded-For": "203.0.113.55"},
        )
        assert res_locked.status_code == 429
        csrf_other = _extract_csrf(res_locked.data)

        # Different IP can still authenticate normally
        res_other_ip = client.post(
            "/login",
            data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf_other},
            headers={"X-Forwarded-For": "198.51.100.77"},
        )
        assert res_other_ip.status_code == 302
    finally:
        store.close()


def test_browser_favicon_and_multitab_login_do_not_clobber_csrf_cookie(tmp_path: Path) -> None:
    cfg, store, app = _make_auth_app(tmp_path)
    try:
        client = app.test_client()

        tab1 = client.get("/login")
        assert tab1.status_code == 200
        csrf_tab1 = _extract_csrf(tab1.data)

        # Chrome automatic /favicon.ico fetch must not 302 -> /login or overwrite CSRF cookie
        fav = client.get("/favicon.ico")
        assert fav.status_code == 204

        # Opening /login in a second tab must not invalidate tab 1's CSRF token
        tab2 = client.get("/login")
        assert tab2.status_code == 200
        csrf_tab2 = _extract_csrf(tab2.data)
        assert csrf_tab2 == csrf_tab1

        ok = client.post(
            "/login",
            data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf_tab1},
        )
        assert ok.status_code == 302
        assert ok.headers["Location"].endswith("/")
        assert client.get("/api/status").status_code == 200
    finally:
        store.close()
