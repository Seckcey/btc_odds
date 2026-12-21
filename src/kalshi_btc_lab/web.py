"""Flask + Waitress health dashboard, authenticated session routes, and JSON telemetry API."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hmac
import ipaddress
import secrets
import socket
import threading
import time
from typing import Any

from flask import Flask, Response, g, jsonify, redirect, render_template_string, request, send_from_directory
from flask.json.provider import DefaultJSONProvider
from waitress.proxy_headers import proxy_headers_middleware

from .analysts.page import ANALYST_PANEL, ANALYST_TABS, SETTINGS_PAGE
from .analysts.routes import register as register_analysts
from .analytics import ParquetAnalytics
from .auth import (
    LOGIN_CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    AuthManager,
    extract_client_ip,
)
from .collectors.public_poller import REST_LIMITATIONS, PublicRestCollector
from .collectors.ws_adapter import KalshiWebSocketAdapter
from .config import LabConfig
from .favorites.api import register as register_favorites
from .favorites.page import FAVORITES_PAGE
from .feed_quality import read_report
from .lab_plan import ALL as LAB_RECIPES, RUN_ID, request_test
from .lab_view import LAB_PAGE
from .replay import get_cached_or_run_replay
from .round_view import round_snapshot
from .storage import OperationalStore
from .time_utils import format_local, parse_utc, utc_iso, utc_now
from .walk_forward import get_cached_or_run_walk_forward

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

PUBLIC_AUTH_PATHS = frozenset(
    {
        "/healthz",
        "/login",
        "/favicon.ico",
        "/static/login.css",
        "/static/favicon.ico",
        "/static/favicon-32.png",
        "/static/apple-touch-icon.png",
        "/static/icon-192.png",
        "/static/apex-mark.webp",
        "/static/apex-banner.webp",
        "/static/site.webmanifest",
    }
)

HEAD_BRAND_LINKS = """<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/site.webmanifest">
<meta name="theme-color" content="#0b1018">"""

LOGIN_HTML = (
    """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in to Apex Odds practice</title>
"""
    + HEAD_BRAND_LINKS
    + """
<link rel="stylesheet" href="/static/login.css">
</head>
<body>
  <main class="login-card">
    <div class="login-hero">
      <img src="/static/apex-banner.webp" alt="Apex Odds Bitcoin 15-Minute Research Console" width="640" height="274">
    </div>
    <div class="login-body">
      <div class="safety-pill">PRACTICE MODE · $0 REAL MONEY AT RISK</div>
      <h1>Apex Odds Sign In</h1>
      <p class="subtitle">Practice predicting Bitcoin prices in 15-minute rounds.</p>
      {% if error_message %}
      <div class="error-banner" role="alert">{{ error_message }}</div>
      {% endif %}
      <form method="post" action="/login" autocomplete="off">
        <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
        <label for="username">Username</label>
        <input id="username" name="username" type="text" required autofocus autocomplete="username">
        <label for="password">Password</label>
        <input id="password" name="password" type="password" required autocomplete="current-password">
        <button type="submit">Sign In to Apex Odds</button>
      </form>
      <p class="footer-note">Practice only. No real money changes hands.</p>
    </div>
  </main>
</body>
</html>
"""
)

ROUND_TILE = """
<article id="round-tile" aria-labelledby="round-name" data-zone="{{ round_zone }}">
  <header class="round-top">
    <div class="round-heading">
      <span class="coin" aria-hidden="true">₿</span>
      <div><h2 id="round-name">Kalshi · Bitcoin 15m</h2><div id="round-period">Looking for the current round…</div></div>
    </div>
    <div class="round-actions">
      <span id="round-state" role="status">Connecting</span>
      <span class="round-clock"><span id="round-clock">--:--</span> left</span>
      {% if not standalone %}
      <a id="round-pop" href="/round" target="apex-round" title="Open this round in a separate window">
        <svg aria-hidden="true" viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6">
          <path d="M9 2h5v5 M14 2 7 9 M6 3H2v11h11v-4"/>
        </svg>Pop out</a>
      {% endif %}
    </div>
  </header>
  <div class="round-body">
    <div class="round-price">
      <div class="round-label">Bitcoin price · BRTI</div>
      <strong id="round-price">—</strong>
      <div id="round-gap">Waiting for prices</div>
      <div class="round-reference"><span>Price to beat</span><b id="round-target">—</b></div>
      <div class="round-reference"><span>60s average</span><b id="round-average">—</b></div>
    </div>
    <div class="round-plot">
      <canvas id="round-chart" role="img" aria-label="Bitcoin price during this round. The dashed gold line marks the price to beat."></canvas>
      <span id="round-empty">Waiting for this round’s first price</span>
    </div>
    <div class="round-quotes">
      <div class="round-label">Kalshi ask prices</div>
      <div class="round-side round-up"><span>↗ Up</span><b id="round-up">—</b></div>
      <div class="round-side round-down"><span>↘ Down</span><b id="round-down">—</b></div>
    </div>
  </div>
  {% block round_details %}{% endblock %}
  <footer class="round-foot">
    <span id="round-ticker">KXBTC15M</span>
    <span id="round-updated">Waiting for a price update</span>
  </footer>
</article>
"""

ROUND_PAGE = (
    """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bitcoin 15m · Apex Odds</title>"""
    + HEAD_BRAND_LINKS
    + """<link rel="stylesheet" href="/static/dashboard.css">
<link rel="stylesheet" href="/static/round.css">
<script src="/static/round.js" defer></script>
</head><body class="round-window"><main>"""
    + ROUND_TILE
    + "</main></body></html>"
)

DASHBOARD_HTML = (
    """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Apex Odds · Bitcoin practice</title>
"""
    + HEAD_BRAND_LINKS
    + """
<link rel="stylesheet" href="/static/dashboard.css">
<link rel="stylesheet" href="/static/round.css">
<link rel="stylesheet" href="/static/maker.css">
<link rel="stylesheet" href="/static/lab.css">
<link rel="stylesheet" href="/static/research.css">
<link rel="stylesheet" href="/static/favorites.css">
{% if auth_enabled %}<link rel="stylesheet" href="/static/analysts.css">{% endif %}
</head>
<body>
<header class="hero-header">
  <div class="brand-identity">
    <img class="brand-mark" src="/static/apex-mark.webp" alt="Apex Odds emblem" width="64" height="64">
    <div class="brand-copy">
      <div class="brand-title-row">
        <h1>Apex Odds</h1>
        <span class="brand-pill" title="Kalshi KXBTC15M Research Lab">Practice only</span>
      </div>
      <div class="brand-tagline">Bitcoin in 15-minute rounds · $0 real money at risk</div>
      <div class="muted mono" id="clock-line">Loading live clock and connection status...</div>
    </div>
  </div>
  <div class="header-right">
    <img class="brand-banner" src="/static/apex-banner.webp" alt="" aria-hidden="true" width="260" height="111">
    <div class="header-actions">
      <div class="badges" id="status-badges"></div>
      {% if auth_enabled %}
      <form method="post" action="/logout">
        <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
        <button type="submit" class="btn-signout">Sign Out ({{ username }})</button>
      </form>
      {% endif %}
    </div>
  </div>
</header>

<nav class="page-nav" aria-label="Main menu">
  <a href="#today">Current round</a>
  <a href="#recipes">Practice recipes</a>
  <a href="#lab">Fair tests</a>
  <a href="#research">Research</a>
  <a href="#favorites">Five-minute favorites</a>
  <a href="#maker-test">Fee test</a>
  <a href="#history">Past results</a>
  <a href="#details">More details</a>
  {% if auth_enabled %}<a href="#settings">Settings</a>{% endif %}
</nav>

<section id="recipes" class="glance-section" aria-labelledby="recipes-title" hidden>
  <div class="section-heading">
    <h2 id="recipes-title">Which recipe works best?</h2>
    <span class="pill-state info" id="quiet-status" role="status">Checking prices…</span>
  </div>
  <p>Each recipe follows the same Bitcoin rounds with its own pretend money. Nothing here can place a real order.</p>
  <p class="lab-callout"><a href="#lab">Try the same budget on all 37 recipes →</a> Compare the last day or week, try four slots together and check for overlapping bets.</p>
  <p><a href="#maker-test">Compare buying now with waiting up to 10 seconds to save on fees</a></p>
  <div class="recipe-panel">
    <label for="quiet-group">What do you want to compare?</label>
    <select id="quiet-group" autocomplete="off">
      <option value="combined" selected>Show all 37 accounts</option>
      <option value="first">First five accounts, including $100</option>
      <option value="execution">Would these orders fill in time?</option>
      <optgroup label="New tests">
        <option value="size">How long can $100 last?</option>
        <option value="goals">Profit goals · 1% to 7%</option>
        <option value="time">When to sell without a profit goal</option>
        <option value="loss">How much to risk on a trade</option>
        <option value="lower">Lower buy prices · up to 10%</option>
        <option value="fills">Slower orders and fewer buyers</option>
        <option value="all">All 25 new tests</option>
      </optgroup>
    </select>
    <label for="quiet-sort">Sort results</label>
    <select id="quiet-sort">
      <option value="original">Original order</option>
      <option value="24">Hot · last 24 hours</option>
      <option value="168">Last 7 days</option>
      <option value="6">Last 6 hours · preview</option>
      <option value="net">Most profit since starting</option>
      <option value="drop">Smallest drop since starting</option>
      <option value="fee">Lowest fees per finished trade</option>
      <option value="trades">Most finished trades</option>
      <option value="name">Recipe name</option>
    </select>
    <p id="quiet-guide"></p>
    <p class="muted" id="quiet-sort-note"></p>
  </div>
  <div id="quiet-health" class="muted"></div>
  <div id="quiet-results" class="card">Loading the practice accounts…</div>
"""
    + ROUND_TILE
    + """
  <div class="card recipe-panel">
    <label for="quiet-choice">See how a recipe works</label>
    <select id="quiet-choice"></select>
    <div id="quiet-detail"></div>
  </div>
</section>

""" + LAB_PAGE + """
<section id="research" class="glance-section" aria-labelledby="research-title" hidden>
  <span class="lab-kicker">PAPER ONLY · AUTOMATIC RESEARCH</span>
  <h2 id="research-title">Daily briefing</h2>
""" + ANALYST_TABS + """
  <p id="research-status" role="status">Waiting for the first report…</p>
  <div id="research-body"></div>
""" + ANALYST_PANEL + """
</section>
""" + FAVORITES_PAGE + SETTINGS_PAGE + """
<section id="maker-test" class="glance-section card" aria-labelledby="maker-title" hidden></section>

<section id="history" class="glance-section" aria-labelledby="past-title" hidden>
  <div class="section-heading"><h2 id="past-title">What would have happened?</h2></div>
  <p>These tests use past prices. No money moved. The same round can appear in more than one test.</p>
  <section class="card">
    <h2>Compare recipes</h2>
    <div id="walk-forward-wrap"><div class="muted">Checking past rounds…</div></div>
  </section>
  <div class="grid recipe-panel">
    <section class="card">
      <h2>How much did the starting price matter?</h2>
      <div id="zone-diag-wrap"></div>
    </section>
    <section class="card">
      <h2>What if orders took longer?</h2>
      <div id="replay-wrap"><div class="muted">Checking order delays…</div></div>
    </section>
  </div>
</section>

<section id="today" class="glance-section" aria-label="Current round">
  <div class="section-heading">
    <h2><span id="main-recipe">Last-minute check</span> · Main practice account</h2>
    <span class="muted">Updates every 3 seconds · <a href="#recipes">Compare practice recipes</a></span>
  </div>
  <div class="glance-grid">
    <article class="card glance-card">
      <div class="glance-top">
        <h3>1. Is Bitcoin above the starting price?</h3>
        <span class="pill-state info" id="glance-feeds-pill">Checking...</span>
      </div>
      <p class="glance-lead" id="glance-feeds-lead">Checking Kalshi order book and 1-second Bitcoin price stream...</p>
      <div class="kv" id="glance-feeds-kv"></div>
    </article>

    <article class="card glance-card">
      <div class="glance-top">
        <h3>2. What is the app doing?</h3>
        <span class="pill-state info" id="glance-bot-pill">Watching</span>
      </div>
      <p class="glance-headline" id="glance-bot-headline">Waiting for first live evaluation...</p>
      <div class="meter-block">
        <div class="meter-labels">
          <span id="glance-lock-label">Seconds into the last minute</span>
          <span class="mono" id="glance-lock-count">0 / 60 seconds</span>
        </div>
        <progress class="meter" id="glance-lock-meter" max="60" value="0"></progress>
      </div>
      <div class="kv" id="glance-bot-kv"></div>
    </article>

    <article class="card glance-card">
      <div class="glance-top">
        <h3>3. How much did we make or lose?</h3>
        <span class="pill-state good" id="glance-scorecard-pill">$0 Real Risk</span>
      </div>
      <div class="hero-metric">
        <span class="hero-metric-label">Profit after fees</span>
        <span class="hero-metric-value mono" id="glance-net-pnl">$0.00</span>
      </div>
      <div class="kv" id="glance-scorecard-kv"></div>
    </article>

    <article class="card glance-card">
      <div class="glance-top">
        <h3>4. How is the 30-day test going?</h3>
        <span class="pill-state good" id="glance-proof-pill">Protected</span>
      </div>
      <p class="glance-lead" id="glance-proof-lead">Collecting 30 separate days of live practice results before any real-money decision.</p>
      <div class="meter-block">
        <div class="meter-labels">
          <span>Days with completed trades</span>
          <span class="mono" id="glance-days-count">0 / 30 days</span>
        </div>
        <progress class="meter" id="glance-days-meter" max="30" value="0"></progress>
      </div>
      <div class="meter-block">
        <div class="meter-labels">
          <span>Stop after 3 losses in the first 100 trades</span>
          <span class="mono" id="glance-brake-count">0 / 3 losses</span>
        </div>
        <progress class="meter meter-warn" id="glance-brake-meter" max="3" value="0"></progress>
      </div>
      <div class="kv" id="glance-proof-kv"></div>
    </article>
  </div>
</section>

<details id="details" class="tech-drawer" open>
  <summary class="tech-summary">
    <span>Prices, rules and connection details</span>
    <span class="tag">Show or hide</span>
  </summary>
  <div class="tech-body">
    <div class="grid">
      <section class="card">
        <h2>Current round <span class="tag" id="active-source-tag">MEASURED (REST + BRTI)</span></h2>
        <div class="kv" id="active-market-kv"></div>
      </section>

      <section class="card">
        <h2>Are prices up to date? <span class="tag">MEASURED</span></h2>
        <div class="kv" id="health-kv"></div>
        <div class="notice">
          <strong id="limitations-heading">Collection Stream Notes:</strong>
          <ul id="limitations-list"></ul>
        </div>
      </section>

      <section class="card">
        <h2>What would it take to earn 3% on 100 contracts? <span class="tag">Example only</span></h2>
        <div id="friction-table-wrap"></div>
      </section>

      <section class="card">
        <h2>What have we counted? <span class="tag">All practice activity</span></h2>
        <div class="kv" id="counters-kv"></div>
        <div class="muted note-sub">
          One order can buy several contracts. A trade is complete when we sell or the round ends.
        </div>
      </section>
    </div>

    <div class="grid">
      <section class="card">
        <h2>Rules for the main recipe <span class="tag" id="coord-phase-tag">Practice</span></h2>
        <div class="kv" id="coordinator-kv"></div>
      </section>

    </div>

    <div class="grid">
      <section class="card">
        <h2>Saved market history <span class="tag">Data checks</span></h2>
        <div class="kv" id="historical-kv"></div>
      </section>

      <section class="card">
        <h2>What others traded <span class="tag">Each trade counted once</span></h2>
        <div id="trades-wrap"></div>
      </section>
    </div>

    <div class="grid">
      <section class="card">
        <h2>How recent rounds ended <span class="tag">Kalshi results</span></h2>
        <div id="settled-wrap"></div>
      </section>

      <section class="card">
        <h2>Connection and price updates <span class="tag">History</span></h2>
        <div id="events-wrap"></div>
      </section>
    </div>
  </div>
</details>

<script src="/static/practice.js" defer></script>
<script src="/static/lab_stats.js" defer></script>
<script src="/static/lab_compare.js" defer></script>
<script src="/static/lab.js" defer></script>
<script src="/static/research.js" defer></script>
<script src="/static/favorites.js" defer></script>
{% if auth_enabled %}<script src="/static/analysts.js" defer></script>{% endif %}
<script src="/static/maker.js" defer></script>
<script src="/static/round.js" defer></script>
<script src="/static/dashboard.js" defer></script>
</body>
</html>
"""
)


class _StrictFiniteJSONProvider(DefaultJSONProvider):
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


def build_status_payload(
    *,
    config: LabConfig,
    store: OperationalStore,
    parquet_analytics: ParquetAnalytics,
    collector: PublicRestCollector | None = None,
    ws_adapter: KalshiWebSocketAdapter | None = None,
    coordinator: Any | None = None,
) -> dict[str, Any]:
    """Assemble provenance-separated telemetry payload for /api/status."""
    now_dt = utc_now()
    tz = config.display_timezone
    db_stats = store.get_db_stats()
    counters = store.get_counters()
    import_audit = store.get_latest_import_audit()

    active_market_summary = None
    if collector and collector.active_market:
        mkt = collector.active_market
        close_dt = parse_utc(mkt.get("close_time"))
        sec_to_close = (close_dt - now_dt).total_seconds() if close_dt else None
        active_market_summary = {
            "ticker": mkt.get("ticker"),
            "title": mkt.get("title"),
            "floor_strike": mkt.get("floor_strike") if mkt.get("floor_strike") is not None else mkt.get("cap_strike"),
            "cap_strike": mkt.get("cap_strike"),
            "strike_type": mkt.get("strike_type"),
            "round_digits": (mkt.get("custom_strike") or {}).get("round_digits"),
            "open_time_utc": mkt.get("open_time"),
            "close_time_utc": mkt.get("close_time"),
            "open_time_local": format_local(mkt.get("open_time"), tz),
            "close_time_local": format_local(mkt.get("close_time"), tz),
            "seconds_to_close": round(sec_to_close, 3) if sec_to_close is not None else None,
            "price_level_structure": mkt.get("price_level_structure"),
            "price_ranges": mkt.get("price_ranges"),
        }

    active_tkr = active_market_summary["ticker"] if active_market_summary else None
    recent_obs = store.get_recent_book_observations(limit=1, ticker=active_tkr)
    latest_db_obs = recent_obs[0] if recent_obs else None
    latest_book: dict[str, Any] | None = None
    if (
        ws_adapter is not None
        and active_tkr
        and hasattr(ws_adapter, "is_live_book_fresh")
        and ws_adapter.is_live_book_fresh(active_tkr, utc_iso(now_dt), max_age_seconds=5.0)
    ):
        ws_bk = ws_adapter.books.get(active_tkr)
        if ws_bk is not None:
            latest_book = ws_bk.summary_dict()
    if latest_book is None and collector and collector.latest_book_summary is not None:
        cand_bk = collector.latest_book_summary
        if active_tkr is None or cand_bk.get("ticker") == active_tkr:
            latest_book = cand_bk
    if latest_book is None and latest_db_obs is not None:
        if active_tkr is None or latest_db_obs.get("ticker") == active_tkr:
            latest_book = {
                "ticker": latest_db_obs["ticker"],
                "source_mode": latest_db_obs["source_mode"],
                "usable": bool(latest_db_obs["usable"]),
                "crossed_book": bool(latest_db_obs["crossed_book"]),
                "degraded_gap_detected": bool(latest_db_obs["degraded_gap_detected"]),
                "local_received_at_utc": latest_db_obs["received_at_utc"],
                "yes": {
                    "bid_dollars": latest_db_obs["yes_bid"],
                    "bid_size_contracts": latest_db_obs["yes_bid_size"],
                    "ask_dollars": latest_db_obs["yes_ask"],
                    "ask_size_contracts": latest_db_obs["yes_ask_size"],
                    "spread_dollars": latest_db_obs["spread_yes"],
                    "bid_depth_contracts": latest_db_obs["yes_bid_depth"],
                },
                "no": {
                    "bid_dollars": latest_db_obs["no_bid"],
                    "bid_size_contracts": latest_db_obs["no_bid_size"],
                    "ask_dollars": latest_db_obs["no_ask"],
                    "ask_size_contracts": latest_db_obs["no_ask_size"],
                    "bid_depth_contracts": latest_db_obs["no_bid_depth"],
                },
            }
    if latest_book is not None:
        bk_dt = parse_utc(latest_book.get("local_received_at_utc"))
        latest_book = {
            **latest_book,
            "age_seconds": round(max(0.0, (now_dt - bk_dt).total_seconds()), 2) if bk_dt is not None else None,
        }

    coll_bk_matches = bool(
        collector
        and collector.latest_book_summary is not None
        and (active_tkr is None or collector.latest_book_summary.get("ticker") == active_tkr)
    )
    friction_yes = (
        collector.latest_friction_yes
        if coll_bk_matches and collector and collector.latest_friction_yes
        else (latest_db_obs.get("friction_yes") if latest_db_obs else None)
    )
    friction_no = (
        collector.latest_friction_no
        if coll_bk_matches and collector and collector.latest_friction_no
        else (latest_db_obs.get("friction_no") if latest_db_obs else None)
    )

    last_poll_age = (
        round(time.monotonic() - collector.last_poll_monotonic, 3)
        if collector and collector.last_poll_monotonic is not None
        else None
    )

    recent_trades = store.get_recent_trades(
        ticker=active_market_summary["ticker"] if active_market_summary else None,
        limit=12,
    )
    for t in recent_trades:
        t["created_time_local"] = format_local(t.get("created_time"), tz)

    recent_settled = store.get_recent_settled_markets(limit=12)
    for s in recent_settled:
        s["close_time_local"] = format_local(s.get("close_time"), tz)

    recent_events = store.get_recent_health_events(limit=15)
    for e in recent_events:
        e["created_at_local"] = format_local(e.get("created_at_utc"), tz)

    raw_brti = (
        ws_adapter.latest_brti
        if (ws_adapter is not None and getattr(ws_adapter, "latest_brti", None))
        else store.get_latest_brti_observation()
    )
    latest_brti: dict[str, Any] | None = None
    brti_eff_age_raw: float | None = None
    if raw_brti is not None:
        brti_recv_dt = parse_utc(raw_brti.get("received_at_utc"))
        recv_age = max(0.0, (now_dt - brti_recv_dt).total_seconds()) if brti_recv_dt else None
        src_ms = raw_brti.get("source_ts_ms")
        src_age = (
            max(0.0, (now_dt.timestamp() * 1000.0 - float(src_ms)) / 1000.0)
            if isinstance(src_ms, (int, float)) and src_ms > 0
            else None
        )
        eff_ages = [a for a in (recv_age, src_age) if a is not None]
        brti_eff_age_raw = max(eff_ages) if eff_ages else None
        brti_age = round(brti_eff_age_raw, 2) if brti_eff_age_raw is not None else None
        vs_strike: float | None = None
        vs_strike_pct: float | None = None
        avg60_vs_strike: float | None = None
        itm_side: str | None = None

        strike_raw = active_market_summary.get("floor_strike") if active_market_summary else None
        if strike_raw is not None:
            try:
                strike_dec = Decimal(str(strike_raw))
                val_dec = Decimal(str(raw_brti["value"]))
                diff_dec = val_dec - strike_dec
                vs_strike = round(float(diff_dec), 2)
                if strike_dec > Decimal("0"):
                    vs_strike_pct = round(float((diff_dec / strike_dec) * Decimal("100")), 4)
                ref_dec = val_dec
                if raw_brti.get("avg_60s_value") is not None:
                    avg60_dec = Decimal(str(raw_brti["avg_60s_value"]))
                    avg60_vs_strike = round(float(avg60_dec - strike_dec), 2)
                    ref_dec = avg60_dec
                strike_type = (active_market_summary or {}).get("strike_type") or "greater_or_equal"
                if strike_type == "less":
                    itm_side = "YES" if ref_dec < strike_dec else "NO"
                elif strike_type == "less_or_equal":
                    itm_side = "YES" if ref_dec <= strike_dec else "NO"
                elif strike_type == "greater":
                    itm_side = "YES" if ref_dec > strike_dec else "NO"
                else:
                    itm_side = "YES" if ref_dec >= strike_dec else "NO"
            except (InvalidOperation, ValueError, TypeError):
                pass

        latest_brti = {
            "index_id": raw_brti.get("index_id"),
            "value": raw_brti.get("value"),
            "avg_60s_value": raw_brti.get("avg_60s_value"),
            "avg_60s_window_size": raw_brti.get("avg_60s_window_size"),
            "final_15m_avg_value": raw_brti.get("final_15m_avg_value"),
            "final_15m_window_size": raw_brti.get("final_15m_window_size"),
            "received_at_utc": raw_brti.get("received_at_utc"),
            "received_at_local": format_local(raw_brti.get("received_at_utc"), tz),
            "age_seconds": brti_age,
            "vs_strike_dollars": vs_strike,
            "vs_strike_pct": vs_strike_pct,
            "avg_60s_vs_strike_dollars": avg60_vs_strike,
            "currently_in_the_money": itm_side,
        }

    ws_status = (
        ws_adapter.status_dict()
        if ws_adapter is not None
        else {
            "enabled": config.credentials_configured,
            "state": "disabled_missing_credentials" if not config.credentials_configured else "not_started",
            "ws_url": config.kalshi_ws_url,
        }
    )

    return {
        "config": config.to_public_dict(),
        "timestamps": {
            "now_utc": utc_iso(now_dt),
            "now_local": format_local(now_dt, tz),
        },
        "measured": {
            "collector": {
                "running": bool(collector and collector.running),
                "polls_completed": collector.polls_completed if collector else 0,
                "valid_books_session": collector.valid_books_session if collector else 0,
                "errors_session": collector.errors_session if collector else 0,
                "consecutive_errors": collector.consecutive_errors if collector else 0,
                "fee_multiplier": collector.fee_multiplier if collector else "1",
                "last_poll_started_utc": collector.last_poll_started_utc if collector else None,
                "last_poll_completed_utc": collector.last_poll_completed_utc if collector else None,
                "last_poll_completed_local": (
                    format_local(collector.last_poll_completed_utc, tz)
                    if collector and collector.last_poll_completed_utc
                    else None
                ),
                "last_poll_age_seconds": last_poll_age,
                "last_valid_book_utc": collector.last_valid_book_utc if collector else None,
                "last_error": collector.last_error if collector else None,
            },
            "active_market": active_market_summary,
            "latest_book": latest_book,
            "latest_brti": latest_brti,
            "storage": db_stats,
            "recent_trades": recent_trades,
            "recent_settled_markets": recent_settled,
            "recent_health_events": recent_events,
        },
        "hypothetical_arithmetic": {
            "simulated_fills_not_executed": True,
            "latest_100_contract_friction": {
                "yes": friction_yes,
                "no": friction_no,
            },
        },
        "statistical_counters": counters,
        "coordinator": coordinator.status_dict() if coordinator is not None else {
            "latest_decision": None,
            "recent_decisions": store.get_recent_coordinator_decisions(limit=12),
            "recent_paper_episodes": store.get_recent_paper_episodes(limit=12),
        },
        "historical_provenance": import_audit,
        "parquet_analytics": parquet_analytics.last_status,
        "unavailable_or_pending": {
            "authenticated_websocket": ws_status,
            "brti_stream": {
                "available": bool(
                    ws_status.get("state") == "connected"
                    and latest_brti is not None
                    and brti_eff_age_raw is not None
                    and brti_eff_age_raw <= 5.0
                ),
                "historical_records_present": db_stats["brti_observations_total"] > 0,
                "reason": "Streaming live CF Benchmarks BRTI"
                if (
                    ws_status.get("state") == "connected"
                    and latest_brti is not None
                    and brti_eff_age_raw is not None
                    and brti_eff_age_raw <= 5.0
                )
                else (
                    "Requires authenticated Kalshi WebSocket credentials"
                    if not config.credentials_configured
                    else "Waiting for fresh live BRTI ticks"
                ),
            },
            "live_order_execution": {
                "enabled": False,
                "reason": "Explicitly prohibited in Phase A read-only / paper mode",
            },
        },
        "limitations": list(REST_LIMITATIONS),
    }


def create_app(
    *,
    config: LabConfig,
    store: OperationalStore,
    parquet_analytics: ParquetAnalytics,
    collector: PublicRestCollector | None = None,
    ws_adapter: KalshiWebSocketAdapter | None = None,
    coordinator: Any | None = None,
    proxy_normalized_by_server: bool = False,
) -> Flask:
    """Create the hardened Flask application serving authentication, dashboard, and telemetry API."""
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.json = _StrictFiniteJSONProvider(app)
    auth_manager = AuthManager(config, store)

    @app.before_request
    def _enforce_authentication() -> Any:
        g.auth_session = None
        if not config.auth_enabled:
            return None
        if request.path in PUBLIC_AUTH_PATHS:
            return None
        session = auth_manager.verify_session(request.cookies.get(SESSION_COOKIE_NAME))
        if session is not None:
            g.auth_session = session
            return None
        if request.path.startswith("/api/"):
            return jsonify({"error": "authentication_required"}), 401
        return redirect("/login")

    @app.after_request
    def _apply_security_headers(response: Response) -> Response:
        response.headers["Content-Security-Policy"] = CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        response.headers["Cache-Control"] = "no-store"
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if request.is_secure or proto == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.get("/favicon.ico")
    def favicon() -> Response:
        assert app.static_folder is not None
        return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon")

    @app.get("/login")
    def login_get() -> Response:
        if config.auth_enabled:
            existing = auth_manager.verify_session(request.cookies.get(SESSION_COOKIE_NAME))
            if existing is not None:
                return redirect("/")
        existing_csrf = request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "")
        if len(existing_csrf) == 48 and all(ch in "0123456789abcdef" for ch in existing_csrf):
            csrf = existing_csrf
        else:
            csrf = secrets.token_hex(24)
        html = render_template_string(LOGIN_HTML, error_message=None, csrf_token=csrf)
        resp = Response(html, mimetype="text/html")
        resp.set_cookie(
            LOGIN_CSRF_COOKIE_NAME,
            csrf,
            httponly=True,
            secure=config.cookie_secure,
            samesite="Lax",
            max_age=900,
            path="/",
        )
        return resp

    @app.post("/login")
    def login_post() -> tuple[Response, int] | Response:
        if not config.auth_enabled:
            return redirect("/")

        form_csrf = request.form.get("csrf_token", "")
        cookie_csrf = request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "")
        if not form_csrf or not cookie_csrf or not hmac.compare_digest(form_csrf, cookie_csrf):
            next_csrf = secrets.token_hex(24)
            html = render_template_string(
                LOGIN_HTML,
                error_message="Session verification failed. Please try signing in again.",
                csrf_token=next_csrf,
            )
            resp = Response(html, status=403, mimetype="text/html")
            resp.set_cookie(
                LOGIN_CSRF_COOKIE_NAME,
                next_csrf,
                httponly=True,
                secure=config.cookie_secure,
                samesite="Lax",
                max_age=900,
                path="/",
            )
            return resp

        if proxy_normalized_by_server:
            client_ip = request.remote_addr or "unknown"
        else:
            client_ip = extract_client_ip(
                request.remote_addr,
                request.headers.get("X-Forwarded-For"),
                config.trusted_proxy_count,
            )
        ok, err_code, session_info = auth_manager.authenticate(
            username=request.form.get("username", ""),
            password=request.form.get("password", ""),
            client_ip=client_ip,
        )
        if not ok or session_info is None:
            next_csrf = secrets.token_hex(24)
            status_code = 429 if err_code == "rate_limited" else 401
            msg = (
                "Too many failed attempts. Please wait 15 minutes before retrying."
                if err_code == "rate_limited"
                else "Invalid username or password."
            )
            html = render_template_string(LOGIN_HTML, error_message=msg, csrf_token=next_csrf)
            resp = Response(html, status=status_code, mimetype="text/html")
            resp.set_cookie(
                LOGIN_CSRF_COOKIE_NAME,
                next_csrf,
                httponly=True,
                secure=config.cookie_secure,
                samesite="Lax",
                max_age=900,
                path="/",
            )
            return resp

        resp = redirect("/")
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            session_info["raw_token"],
            httponly=True,
            secure=config.cookie_secure,
            samesite="Lax",
            max_age=config.session_ttl_seconds,
            path="/",
        )
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/")
        return resp

    @app.post("/logout")
    def logout_post() -> Response:
        if config.auth_enabled:
            session = getattr(g, "auth_session", None)
            form_csrf = request.form.get("csrf_token", "")
            if not session or not form_csrf or not hmac.compare_digest(form_csrf, session["csrf_token"]):
                return Response("Forbidden", status=403, mimetype="text/plain")
            auth_manager.revoke_session(request.cookies.get(SESSION_COOKIE_NAME))
        resp = redirect("/login")
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.get("/")
    def index() -> Response:
        session = getattr(g, "auth_session", None)
        html = render_template_string(
            DASHBOARD_HTML,
            round_zone=config.display_timezone,
            standalone=False,
            auth_enabled=config.auth_enabled,
            csrf_token=session["csrf_token"] if session else "",
            username=session["username"] if session else config.dashboard_username,
        )
        return Response(html, mimetype="text/html")

    @app.get("/round")
    def round_window() -> Response:
        html = render_template_string(ROUND_PAGE, round_zone=config.display_timezone, standalone=True)
        return Response(html, mimetype="text/html")

    @app.get("/api/current-round")
    def current_round() -> Response:
        return jsonify(round_snapshot(collector, ws_adapter, utc_now(), request.args.get("since_ms", type=int)))

    @app.get("/healthz")
    def healthz() -> tuple[Response, int]:
        try:
            db_ok = store.ping()
        except Exception:  # pragma: no cover
            db_ok = False

        collector_ok = True
        last_age = None
        if collector is not None:
            if collector.last_poll_monotonic is not None:
                last_age = round(time.monotonic() - collector.last_poll_monotonic, 3)
            max_allowed_age = max(60.0, config.poll_interval_seconds * 15.0)
            collector_ok = collector.running and (last_age is None or last_age <= max_allowed_age)

        healthy = db_ok and collector_ok
        if config.auth_enabled:
            authed = auth_manager.verify_session(request.cookies.get(SESSION_COOKIE_NAME)) is not None
            if not authed:
                return jsonify({"ok": healthy}), (200 if healthy else 503)

        stats = store.get_db_stats() if db_ok else {}
        payload = {
            "ok": healthy,
            "execution_mode": config.execution_mode,
            "series_ticker": config.series_ticker,
            "db_ok": db_ok,
            "collector_running": bool(collector and collector.running),
            "active_ticker": collector.active_ticker if collector else None,
            "last_poll_age_seconds": last_age,
            "books_total": stats.get("book_observations_total"),
            "timestamp_utc": utc_iso(),
        }
        return jsonify(payload), (200 if healthy else 503)

    @app.get("/api/practice")
    def practice_results() -> Response:
        # The companion publishes an atomic, display-only summary. No broker or database access.
        try:
            data = (config.data_dir / "quiet" / "results.json").read_bytes()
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
                from .lab_plan import read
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
        token = request.headers.get("X-Practice-CSRF", "")
        if not token.isascii() or not token or (config.auth_enabled and (
                not g.auth_session or not hmac.compare_digest(token, g.auth_session["csrf_token"]))):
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

    @app.get("/api/status")
    def api_status() -> Response:
        return jsonify(
            build_status_payload(
                config=config,
                store=store,
                parquet_analytics=parquet_analytics,
                collector=collector,
                ws_adapter=ws_adapter,
                coordinator=coordinator,
            )
        )

    @app.get("/api/coverage-audit")
    def api_coverage_audit() -> Response:
        audit = store.get_latest_import_audit()
        return jsonify(
            {
                "historical_import": audit,
                "live_storage": store.get_db_stats(),
                "parquet_analytics": parquet_analytics.last_status,
            }
        )

    @app.get("/api/observations")
    def api_observations() -> Response:
        raw_limit = request.args.get("limit", "50")
        try:
            limit = max(1, min(200, int(raw_limit)))
        except ValueError:
            limit = 50
        return jsonify(
            {
                "book_observations": store.get_recent_book_observations(limit=limit),
                "public_trades": store.get_recent_trades(limit=limit),
                "health_events": store.get_recent_health_events(limit=limit),
            }
        )

    @app.get("/api/replay-summary")
    def api_replay_summary() -> Response:
        return jsonify(
            get_cached_or_run_replay(
                store=store,
                raw_dir=config.raw_dir,
                cache_dir=config.parquet_dir,
                balance_precision=config.balance_precision,
                allow_compute=False,
            )
        )

    @app.get("/api/walk-forward")
    def api_walk_forward() -> Response:
        return jsonify(
            get_cached_or_run_walk_forward(
                store=store,
                raw_dir=config.raw_dir,
                cache_dir=config.parquet_dir,
                balance_precision=config.balance_precision,
                allow_compute=False,
            )
        )

    return app
