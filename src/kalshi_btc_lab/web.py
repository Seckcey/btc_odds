"""Flask + Waitress health dashboard and JSON telemetry API for Kalshi KXBTC15M lab."""

from __future__ import annotations

from datetime import datetime
import time
from typing import Any

from flask import Flask, Response, jsonify, render_template_string, request

from .analytics import ParquetAnalytics
from .collectors.public_poller import REST_LIMITATIONS, PublicRestCollector
from .collectors.ws_adapter import KalshiWebSocketAdapter
from .config import LabConfig
from .storage import OperationalStore
from .time_utils import format_local, parse_utc, utc_iso, utc_now

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kalshi KXBTC15M Research Lab</title>
<style>
  :root {
    --bg: #0b1018;
    --panel: #121a26;
    --border: #233044;
    --text: #e6edf5;
    --muted: #8ea0b8;
    --accent: #38bdf8;
    --good: #22c55e;
    --warn: #f59e0b;
    --bad: #ef4444;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 20px;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.45;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 14px;
    margin-bottom: 18px;
  }
  h1 { margin: 0; font-size: 20px; letter-spacing: 0.2px; }
  .badges { display: flex; flex-wrap: wrap; gap: 8px; }
  .badge {
    font-family: var(--mono);
    font-size: 12px;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: var(--panel);
  }
  .badge.good { border-color: #166534; color: #86efac; background: #052e16; }
  .badge.warn { border-color: #92400e; color: #fcd34d; background: #2d1603; }
  .badge.info { border-color: #075985; color: #7dd3fc; background: #082f49; }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
    gap: 16px;
    margin-bottom: 16px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
  }
  .card h2 {
    margin: 0 0 12px 0;
    font-size: 14px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--accent);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .tag {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    border: 1px solid var(--border);
    padding: 2px 6px;
    border-radius: 4px;
    text-transform: none;
    letter-spacing: 0;
  }
  .kv { display: grid; grid-template-columns: 1fr auto; gap: 6px 12px; }
  .kv .k { color: var(--muted); }
  .kv .v { font-family: var(--mono); text-align: right; }
  table {
    width: 100%;
    border-collapse: collapse;
    font-family: var(--mono);
    font-size: 12px;
  }
  th, td {
    text-align: left;
    padding: 6px 8px;
    border-bottom: 1px solid var(--border);
  }
  th { color: var(--muted); font-weight: 600; }
  .num { text-align: right; }
  .notice {
    border-left: 3px solid var(--warn);
    background: #1a150b;
    padding: 10px 12px;
    border-radius: 4px;
    font-size: 12px;
    color: #fde68a;
    margin-top: 10px;
  }
  ul { margin: 6px 0 0 18px; padding: 0; }
  .mono { font-family: var(--mono); }
  .muted { color: var(--muted); }
  .ok { color: var(--good); }
  .warn-text { color: var(--warn); }
  .bad-text { color: var(--bad); }
</style>
</head>
<body>
<header>
  <div>
    <h1>Kalshi KXBTC15M Research Lab</h1>
    <div class="muted mono" id="clock-line">Loading telemetry...</div>
  </div>
  <div class="badges" id="status-badges"></div>
</header>

<div class="grid">
  <section class="card">
    <h2>Active 15m Contract <span class="tag">MEASURED (REST)</span></h2>
    <div class="kv" id="active-market-kv"></div>
  </section>

  <section class="card">
    <h2>Collection Health &amp; Freshness <span class="tag">MEASURED</span></h2>
    <div class="kv" id="health-kv"></div>
    <div class="notice">
      <strong>REST Polling Limitations (Not Authenticated L2/BRTI Stream):</strong>
      <ul id="limitations-list"></ul>
    </div>
  </section>

  <section class="card">
    <h2>Live +3% Net Target Friction (100 Contracts) <span class="tag">HYPOTHETICAL ARITHMETIC</span></h2>
    <div id="friction-table-wrap"></div>
  </section>

  <section class="card">
    <h2>Sample Integrity Counters <span class="tag">SEPARATED COUNTS</span></h2>
    <div class="kv" id="counters-kv"></div>
    <div class="muted" style="margin-top:10px;font-size:12px;">
      Evaluations, orders, fills, contracts, completed episodes, and distinct markets are always tracked independently.
    </div>
  </section>
</div>

<div class="grid">
  <section class="card">
    <h2>Historical Import &amp; Storage Audit <span class="tag">PROVENANCE + PARQUET</span></h2>
    <div class="kv" id="historical-kv"></div>
  </section>

  <section class="card">
    <h2>Recent Public Trades <span class="tag">DEDUPLICATED TAPE</span></h2>
    <div id="trades-wrap"></div>
  </section>
</div>

<div class="grid">
  <section class="card">
    <h2>Recent Settled KXBTC15M Windows <span class="tag">OFFICIAL OUTCOMES</span></h2>
    <div id="settled-wrap"></div>
  </section>

  <section class="card">
    <h2>Recent Data-Health &amp; Rotation Events <span class="tag">AUDIT LOG</span></h2>
    <div id="events-wrap"></div>
  </section>
</div>

<script>
function fmt(v, fallback="--") { return (v === null || v === undefined || v === "") ? fallback : String(v); }
function kvHtml(rows) {
  return rows.map(([k, v, cls]) => `<div class="k">${k}</div><div class="v ${cls || ''}">${fmt(v)}</div>`).join("");
}

async function refresh() {
  try {
    const res = await fetch("/api/status", { cache: "no-store" });
    const d = await res.json();
    const m = d.measured;
    const c = m.collector;
    const mk = m.active_market;
    const bk = m.latest_book;
    const ws = d.unavailable_or_pending.authenticated_websocket;

    document.getElementById("clock-line").textContent =
      `Local (${d.config.display_timezone}): ${fmt(d.timestamps.now_local)}  |  UTC: ${fmt(d.timestamps.now_utc)}`;

    const badges = [
      `<span class="badge info">SERIES: ${d.config.series_ticker} ONLY</span>`,
      `<span class="badge good">MODE: ${d.config.execution_mode.toUpperCase()}</span>`,
      `<span class="badge ${c.running ? 'good' : 'warn'}">REST POLLER: ${c.running ? 'RUNNING' : 'IDLE'}</span>`,
      `<span class="badge ${ws.enabled ? 'good' : 'warn'}">AUTH WS / BRTI: ${ws.state.toUpperCase()}</span>`,
    ];
    document.getElementById("status-badges").innerHTML = badges.join("");

    document.getElementById("active-market-kv").innerHTML = kvHtml([
      ["Active Ticker", mk ? mk.ticker : "No open window"],
      ["Official Strike", mk && mk.floor_strike !== null ? "$" + mk.floor_strike : "--"],
      ["Comparator / Precision", mk ? `${mk.strike_type || '--'} (round ${mk.round_digits || '2'})` : "--"],
      ["Window Open (PT)", mk ? mk.open_time_local : "--"],
      ["Window Close (PT)", mk ? mk.close_time_local : "--"],
      ["Seconds to Close", mk && mk.seconds_to_close !== null ? mk.seconds_to_close.toFixed(1) + "s" : "--"],
      ["YES Bid / Ask", bk ? `${fmt(bk.yes.bid_dollars)} (${fmt(bk.yes.bid_size_contracts)}) / ${fmt(bk.yes.ask_dollars)} (${fmt(bk.yes.ask_size_contracts)})` : "--"],
      ["NO Bid / Ask", bk ? `${fmt(bk.no.bid_dollars)} (${fmt(bk.no.bid_size_contracts)}) / ${fmt(bk.no.ask_dollars)} (${fmt(bk.no.ask_size_contracts)})` : "--"],
      ["YES Spread", bk ? fmt(bk.yes.spread_dollars) : "--"],
      ["Total Bid Depth (YES / NO)", bk ? `${fmt(bk.yes.bid_depth_contracts)} / ${fmt(bk.no.bid_depth_contracts)}` : "--"],
      ["Crossed / Gap Flag", bk ? `${bk.crossed_book} / ${bk.degraded_gap_detected}` : "--"],
    ]);

    document.getElementById("health-kv").innerHTML = kvHtml([
      ["Polls (session)", c.polls_completed],
      ["Valid Books (session / total)", `${c.valid_books_session} / ${m.storage.valid_books_total}`],
      ["Last Receipt (PT)", c.last_poll_completed_local],
      ["Last Poll Age", c.last_poll_age_seconds !== null ? c.last_poll_age_seconds.toFixed(1) + "s" : "--"],
      ["Median / Max Book Latency", `${fmt(m.storage.recent_200_book_latency_ms_median)} ms / ${fmt(m.storage.recent_200_book_latency_ms_max)} ms`],
      ["Exchange Quote Timestamp", "Unavailable over public REST", "warn-text"],
      ["Deduplicated Public Trades", m.storage.public_trades_total],
      ["BRTI Observations", m.storage.brti_observations_total],
      ["Errors (session / health total)", `${c.errors_session} / ${m.storage.health_warnings_and_errors_total}`],
    ]);

    document.getElementById("limitations-list").innerHTML =
      d.limitations.map(item => `<li>${item}</li>`).join("");

    const fr = d.hypothetical_arithmetic.latest_100_contract_friction;
    if (!fr || (!fr.yes && !fr.no)) {
      document.getElementById("friction-table-wrap").innerHTML = `<div class="muted">Waiting for first live book observation...</div>`;
    } else {
      const rows = [fr.yes, fr.no].filter(Boolean);
      document.getElementById("friction-table-wrap").innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Side</th><th class="num">Ask</th><th class="num">Cost C</th>
              <th class="num">1.03*C</th><th class="num">+3% Bid</th>
              <th class="num">Move / Ticks</th><th class="num">Immed Drag</th><th>Status</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map(r => `
              <tr>
                <td>${r.side.toUpperCase()}</td>
                <td class="num">${fmt(r.best_ask_dollars)}</td>
                <td class="num">$${fmt(r.committed_cash_C_usd)}</td>
                <td class="num">$${fmt(r.required_net_proceeds_usd)}</td>
                <td class="num">${fmt(r.first_qualifying_grid_bid, "UNREACHABLE")}</td>
                <td class="num">${r.required_bid_move_dollars ? "+" + r.required_bid_move_dollars + " (" + r.ticks_above_best_bid + "t)" : "--"}</td>
                <td class="num">${r.immediate_liquidation_drag ? (Number(r.immediate_liquidation_drag)*100).toFixed(2) + "%" : "--"}</td>
                <td>${r.eligible_for_study_entry ? '<span class="ok">ELIGIBLE</span>' : '<span class="warn-text">' + r.ineligible_reasons.join(", ") + '</span>'}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>`;
    }

    const cnt = d.statistical_counters;
    document.getElementById("counters-kv").innerHTML = kvHtml([
      ["Model Evaluations", cnt.model_evaluations],
      ["Paper Orders Submitted", cnt.orders_submitted],
      ["Paper Fills Recorded", cnt.fills_recorded],
      ["Contracts Traded", cnt.contracts_traded],
      ["Completed Position Episodes", cnt.completed_position_episodes],
      ["Distinct Live Markets Observed", cnt.distinct_markets_observed],
    ]);

    const h = d.historical_provenance;
    const p = d.parquet_analytics;
    const hSum = h && h.summary ? h.summary : null;
    document.getElementById("historical-kv").innerHTML = kvHtml([
      ["Manifest Files Verified", h ? `${h.files_verified} (${h.manifest_verified ? 'OK' : 'FAIL'})` : "Not imported"],
      ["Historical Settled Markets", hSum ? hSum.total_unique_settled_records : 0],
      ["Apr-Nov Study / Missing Slots", hSum ? `${hSum.study_rows} / ${hSum.missing_grid_slots} across ${hSum.gap_runs} gaps` : "--"],
      ["Flagged Anomalies", hSum ? JSON.stringify(hSum.anomaly_counts) : "--"],
      ["Descriptive Minute Candles", m.storage.minute_candles_descriptive_total + " (non-executable)"],
      ["Excluded Legacy Coinbase Rows", hSum ? hSum.excluded_legacy_coinbase_rows : 0],
      ["Live Settled Windows Captured", m.storage.markets_live_settled],
      ["Parquet / DuckDB", p ? `pyarrow=${p.pyarrow_available}, duckdb=${p.duckdb_available}` : "--"],
    ]);

    const trades = m.recent_trades || [];
    document.getElementById("trades-wrap").innerHTML = trades.length ? `
      <table>
        <thead><tr><th>Time (PT)</th><th>Ticker</th><th>Taker</th><th class="num">YES</th><th class="num">Qty</th></tr></thead>
        <tbody>${trades.slice(0, 8).map(t => `
          <tr>
            <td>${fmt(t.created_time_local)}</td>
            <td>${t.ticker.replace("KXBTC15M-", "")}</td>
            <td>${fmt(t.taker_side)}</td>
            <td class="num">${t.yes_price_dollars}</td>
            <td class="num">${t.count_fp}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No public trades recorded yet.</div>`;

    const settled = m.recent_settled_markets || [];
    document.getElementById("settled-wrap").innerHTML = settled.length ? `
      <table>
        <thead><tr><th>Ticker</th><th>Close (PT)</th><th class="num">Strike</th><th class="num">Exp</th><th>Result</th></tr></thead>
        <tbody>${settled.slice(0, 8).map(s => `
          <tr>
            <td>${s.ticker.replace("KXBTC15M-", "")}</td>
            <td>${fmt(s.close_time_local)}</td>
            <td class="num">${fmt(s.floor_strike_text)}</td>
            <td class="num">${fmt(s.expiration_value_text)}</td>
            <td>${s.result.toUpperCase()}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No settled records yet.</div>`;

    const events = m.recent_health_events || [];
    document.getElementById("events-wrap").innerHTML = events.length ? `
      <table>
        <thead><tr><th>Time (PT)</th><th>Severity</th><th>Type</th><th>Message</th></tr></thead>
        <tbody>${events.slice(0, 8).map(e => `
          <tr>
            <td>${fmt(e.created_at_local)}</td>
            <td>${e.severity}</td>
            <td>${e.event_type}</td>
            <td>${e.message}</td>
          </tr>`).join("")}
        </tbody>
      </table>` : `<div class="muted">No events recorded yet.</div>`;
  } catch (err) {
    document.getElementById("clock-line").textContent = "Error loading /api/status: " + err;
  }
}

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def build_status_payload(
    *,
    config: LabConfig,
    store: OperationalStore,
    parquet_analytics: ParquetAnalytics,
    collector: PublicRestCollector | None = None,
    ws_adapter: KalshiWebSocketAdapter | None = None,
) -> dict[str, Any]:
    """Assemble provenance-separated telemetry payload for /api/status."""
    now_dt = utc_now()
    tz = config.display_timezone
    db_stats = store.get_db_stats()
    counters = store.get_counters()
    import_audit = store.get_latest_import_audit()
    recent_obs = store.get_recent_book_observations(limit=1)
    latest_db_obs = recent_obs[0] if recent_obs else None

    active_market_summary = None
    if collector and collector.active_market:
        mkt = collector.active_market
        close_dt = parse_utc(mkt.get("close_time"))
        sec_to_close = (close_dt - now_dt).total_seconds() if close_dt else None
        active_market_summary = {
            "ticker": mkt.get("ticker"),
            "title": mkt.get("title"),
            "floor_strike": mkt.get("floor_strike"),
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

    latest_book = collector.latest_book_summary if collector else None
    if latest_book is None and latest_db_obs is not None:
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

    friction_yes = (
        collector.latest_friction_yes
        if collector and collector.latest_friction_yes
        else (latest_db_obs.get("friction_yes") if latest_db_obs else None)
    )
    friction_no = (
        collector.latest_friction_no
        if collector and collector.latest_friction_no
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
        "historical_provenance": import_audit,
        "parquet_analytics": parquet_analytics.last_status,
        "unavailable_or_pending": {
            "authenticated_websocket": ws_status,
            "brti_stream": {
                "available": db_stats["brti_observations_total"] > 0,
                "reason": "Requires authenticated Kalshi WebSocket credentials"
                if not config.credentials_configured
                else "Waiting for ticks",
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
) -> Flask:
    """Create the Flask application serving the health API and dashboard."""
    app = Flask(__name__)

    @app.get("/")
    def index() -> Response:
        return Response(render_template_string(DASHBOARD_HTML), mimetype="text/html")

    @app.get("/healthz")
    def healthz() -> tuple[Response, int]:
        try:
            stats = store.get_db_stats()
            db_ok = True
        except Exception as exc:  # pragma: no cover
            stats = {"error": str(exc)}
            db_ok = False

        collector_ok = True
        last_age = None
        if collector is not None:
            if collector.last_poll_monotonic is not None:
                last_age = round(time.monotonic() - collector.last_poll_monotonic, 3)
            max_allowed_age = max(60.0, config.poll_interval_seconds * 15.0)
            collector_ok = collector.running and (last_age is None or last_age <= max_allowed_age)

        healthy = db_ok and collector_ok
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

    @app.get("/api/status")
    def api_status() -> Response:
        return jsonify(
            build_status_payload(
                config=config,
                store=store,
                parquet_analytics=parquet_analytics,
                collector=collector,
                ws_adapter=ws_adapter,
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

    return app
