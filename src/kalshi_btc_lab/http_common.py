"""Security headers, strict JSON and proxy handling shared by the dashboard and the Paper site."""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from typing import Any

from flask.json.provider import DefaultJSONProvider
from waitress.proxy_headers import proxy_headers_middleware

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "manifest-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class StrictFiniteJSONProvider(DefaultJSONProvider):
    """Refuse non-standard NaN / Infinity JSON tokens on every jsonify() response."""

    def dumps(self, obj: Any, **kwargs: Any) -> str:
        kwargs["allow_nan"] = False
        return super().dumps(obj, **kwargs)


class DynamicTrustedProxyMiddleware:
    """WSGI wrapper around Waitress proxy_headers_middleware supporting lazy DNS resolution (e.g. Docker `caddy`)."""

    DNS_CACHE_TTL_SECONDS = 30.0

    def __init__(
        self,
        app: Any,
        *,
        trusted_proxy: str | None,
        trusted_proxy_count: int,
        trusted_proxy_headers: set[str] | None = None,
    ) -> None:
        self.app = app
        self.raw_trusted_proxy = (trusted_proxy or "").strip()
        self.trusted_proxy_count = int(trusted_proxy_count)
        self.trusted_proxy_headers = trusted_proxy_headers or {"x-forwarded-for", "x-forwarded-proto"}
        self._lock = threading.Lock()
        self._cached_ips: set[str] = set()
        self._cache_expires_mono = 0.0
        self._untrusted_handler = proxy_headers_middleware(
            app,
            clear_untrusted=True,
        )
        self._handler_by_ip: dict[str, Any] = {}

    def _resolve_trusted_ips(self) -> set[str] | None:
        if self.trusted_proxy_count <= 0 or not self.raw_trusted_proxy:
            return set()
        if self.raw_trusted_proxy == "*":
            return None  # wildcard trust
        try:
            return {str(ipaddress.ip_address(self.raw_trusted_proxy))}
        except ValueError:
            pass

        now_m = time.monotonic()
        with self._lock:
            if self._cached_ips and now_m < self._cache_expires_mono:
                return set(self._cached_ips)

        resolved: set[str] = set()
        try:
            infos = socket.getaddrinfo(self.raw_trusted_proxy, None)
            for info in infos:
                sockaddr = info[4]
                if sockaddr and sockaddr[0]:
                    try:
                        resolved.add(str(ipaddress.ip_address(sockaddr[0])))
                    except ValueError:
                        continue
        except OSError:
            resolved = set()

        if resolved:
            with self._lock:
                self._cached_ips = set(resolved)
                self._cache_expires_mono = now_m + self.DNS_CACHE_TTL_SECONDS
        return resolved

    def _handler_for_peer(self, peer_ip: str) -> Any:
        with self._lock:
            h = self._handler_by_ip.get(peer_ip)
            if h is None:
                h = proxy_headers_middleware(
                    self.app,
                    trusted_proxy=peer_ip,
                    trusted_proxy_count=self.trusted_proxy_count,
                    trusted_proxy_headers=self.trusted_proxy_headers,
                    clear_untrusted=True,
                )
                self._handler_by_ip[peer_ip] = h
            return h

    def __call__(self, environ: dict[str, Any], start_response: Any) -> Any:
        if self.trusted_proxy_count <= 0 or not self.raw_trusted_proxy:
            return self._untrusted_handler(environ, start_response)
        trusted_ips = self._resolve_trusted_ips()
        if trusted_ips is None:
            return self._handler_for_peer("*")(environ, start_response)
        remote_addr = str(environ.get("REMOTE_ADDR") or "").strip()
        if remote_addr and remote_addr in trusted_ips:
            return self._handler_for_peer(remote_addr)(environ, start_response)
        return self._untrusted_handler(environ, start_response)


def secure_headers(response: Any, request: Any) -> None:
    """The same headers on every response. Pages and data are never cached."""
    response.headers["Content-Security-Policy"] = CSP_HEADER
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Cache-Control"] = "no-store"
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if request.is_secure or proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
