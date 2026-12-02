"""Password authentication, session management, CSRF protection, and brute-force rate limiting."""

from __future__ import annotations

from datetime import timedelta
import hashlib
import hmac
import secrets
import time
from typing import Any

from werkzeug.security import check_password_hash, generate_password_hash

from .config import LabConfig
from .storage import OperationalStore
from .time_utils import utc_iso, utc_now

SESSION_COOKIE_NAME = "kalshi_lab_session"
LOGIN_CSRF_COOKIE_NAME = "__kalshi_login_csrf"
MAX_FAILED_ATTEMPTS = 8
RATE_LIMIT_WINDOW_SECONDS = 900
MIN_PASSWORD_LENGTH = 12


def hash_password(plaintext: str) -> str:
    """Hash a dashboard password using scrypt."""
    if len(plaintext) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    return generate_password_hash(plaintext, method="scrypt")


def verify_password(password_hash: str, candidate: str) -> bool:
    """Constant-time verification against a stored scrypt/werkzeug password hash."""
    if not password_hash or not candidate:
        return False
    return check_password_hash(password_hash, candidate)


def extract_client_ip(
    remote_addr: str | None,
    x_forwarded_for: str | None,
    trusted_proxy_count: int,
) -> str:
    """Extract client IP safely, trusting X-Forwarded-For only up to trusted_proxy_count hops."""
    if trusted_proxy_count <= 0 or not x_forwarded_for:
        return remote_addr or "unknown"
    parts = [p.strip() for p in x_forwarded_for.split(",") if p.strip()]
    if len(parts) >= trusted_proxy_count:
        return parts[-trusted_proxy_count]
    return remote_addr or "unknown"


class AuthManager:
    """SQLite-backed session and brute-force defense manager."""

    def __init__(self, config: LabConfig, store: OperationalStore) -> None:
        self.config = config
        self.store = store

    def _hash_token(self, raw_token: str) -> str:
        secret = (self.config.dashboard_session_secret or "").encode("utf-8")
        return hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def is_rate_limited(self, client_ip: str) -> bool:
        since_epoch = int(time.time()) - RATE_LIMIT_WINDOW_SECONDS
        failed = self.store.count_recent_failed_logins(client_ip, since_epoch)
        return failed >= MAX_FAILED_ATTEMPTS

    def authenticate(
        self,
        *,
        username: str,
        password: str,
        client_ip: str,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Verify credentials, enforce per-IP rate limits, and issue an opaque session token."""
        if not self.config.auth_enabled:
            raise RuntimeError("authenticate() called when auth_enabled is False")

        now_epoch = int(time.time())
        if self.is_rate_limited(client_ip):
            self.store.record_health_event(
                session_id=None,
                severity="warning",
                event_type="auth_rate_limited",
                source="auth",
                message=f"Login blocked by brute-force rate limit for client IP {client_ip}",
                details={"client_ip": client_ip, "window_seconds": RATE_LIMIT_WINDOW_SECONDS},
            )
            return False, "rate_limited", None

        expected_user = self.config.dashboard_username.encode("utf-8")
        supplied_user = (username or "").strip().encode("utf-8")
        user_ok = hmac.compare_digest(supplied_user, expected_user)
        # Always run scrypt verification even when username mismatches to reduce timing oracle.
        pw_ok = verify_password(self.config.dashboard_password_hash or "", password or "")
        ok = user_ok and pw_ok

        self.store.record_login_attempt(client_ip=client_ip, attempted_at_epoch=now_epoch, succeeded=ok)
        if not ok:
            self.store.record_health_event(
                session_id=None,
                severity="warning",
                event_type="auth_login_failed",
                source="auth",
                message=f"Failed dashboard login attempt from {client_ip}",
                details={"client_ip": client_ip},
            )
            return False, "invalid_credentials", None

        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_hex(24)
        token_hash = self._hash_token(raw_token)
        now_dt = utc_now()
        expires_dt = now_dt + timedelta(seconds=self.config.session_ttl_seconds)

        self.store.create_auth_session(
            session_token_hash=token_hash,
            username=self.config.dashboard_username,
            csrf_token=csrf_token,
            created_at_utc=utc_iso(now_dt),
            expires_at_utc=utc_iso(expires_dt),
            client_ip=client_ip,
        )
        return True, None, {
            "raw_token": raw_token,
            "csrf_token": csrf_token,
            "username": self.config.dashboard_username,
            "expires_at_utc": utc_iso(expires_dt),
        }

    def verify_session(self, raw_token: str | None) -> dict[str, Any] | None:
        """Return active session row dict if cookie token is valid, non-revoked, and unexpired."""
        if not raw_token or not self.config.auth_enabled:
            return None
        token_hash = self._hash_token(raw_token)
        return self.store.get_valid_auth_session(token_hash, utc_iso())

    def revoke_session(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        token_hash = self._hash_token(raw_token)
        self.store.revoke_auth_session(token_hash)
