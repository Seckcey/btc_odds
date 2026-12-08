"""Append-only raw JSONL event storage and SQLite WAL operational metadata store."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterable

from .time_utils import utc_iso

STATISTICAL_COUNTERS = (
    "model_evaluations",
    "orders_submitted",
    "fills_recorded",
    "contracts_traded",
    "completed_position_episodes",
    "distinct_markets_observed",
)

LIFETIME_TOTAL_COUNTERS = (
    "book_observations_total",
    "valid_books_total",
    "public_trades_total",
)


def _safe_segment(value: str | None, fallback: str = "_global") -> str:
    if not value:
        return fallback
    cleaned = "".join(ch for ch in value if ch.isalnum() or ch in ("-", "_", "."))
    return cleaned or fallback


class RawEventWriter:
    """Thread-safe append-only raw event writer partitioned by UTC date and market ticker."""

    def __init__(self, raw_dir: Path, session_id: str) -> None:
        self.raw_dir = raw_dir
        self.session_id = session_id
        self._lock = threading.Lock()
        self.raw_dir.mkdir(parents=True, exist_ok=True)

    def append(
        self,
        *,
        stream: str,
        payload: dict[str, Any],
        ticker: str | None = None,
        received_at_utc: str | None = None,
    ) -> str:
        """Append one JSONL record with receipt and monotonic metadata; return relative path."""
        ts = received_at_utc or utc_iso()
        date_part = ts[:10] if len(ts) >= 10 else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        market_part = _safe_segment(ticker)
        stream_part = _safe_segment(stream, "events")
        rel_path = Path(f"date={date_part}") / f"market={market_part}" / f"{stream_part}.jsonl"
        target = self.raw_dir / rel_path
        envelope = {
            "schema_version": 1,
            "session_id": self.session_id,
            "received_at_utc": ts,
            "monotonic_ns": time.monotonic_ns(),
            **payload,
        }
        line = json.dumps(envelope, separators=(",", ":"), allow_nan=False) + "\n"
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        return rel_path.as_posix()

    def compress_market_raw_files(self, ticker: str) -> list[str]:
        """Atomically gzip uncompressed .jsonl files for a closed market ticker."""
        market_part = _safe_segment(ticker)
        compressed: list[str] = []
        with self._lock:
            for jsonl_path in sorted(self.raw_dir.glob(f"date=*/market={market_part}/*.jsonl")):
                gz_path = jsonl_path.with_name(jsonl_path.name + ".gz")
                tmp_path = jsonl_path.with_name(jsonl_path.name + ".gz.tmp")
                with gzip.open(tmp_path, "wb", compresslevel=6) as dst:
                    if gz_path.exists():
                        with gzip.open(gz_path, "rb") as prev_gz:
                            shutil.copyfileobj(prev_gz, dst)
                    with jsonl_path.open("rb") as src:
                        shutil.copyfileobj(src, dst)
                # Verify gzip stream readability before replacing
                with gzip.open(tmp_path, "rb") as check:
                    while check.read(65536):
                        pass
                tmp_path.replace(gz_path)
                jsonl_path.unlink()
                compressed.append(gz_path.relative_to(self.raw_dir).as_posix())
        return compressed

    def compress_prior_global_files(self, current_date_utc: str) -> list[str]:
        """Atomically gzip _global/*.jsonl files (such as brti_ws.jsonl) from prior UTC dates."""
        compressed: list[str] = []
        with self._lock:
            for jsonl_path in sorted(self.raw_dir.glob("date=*/market=_global/*.jsonl")):
                date_folder = jsonl_path.parent.parent.name
                if not date_folder.startswith("date=") or date_folder[5:] >= current_date_utc:
                    continue
                gz_path = jsonl_path.with_name(jsonl_path.name + ".gz")
                tmp_path = jsonl_path.with_name(jsonl_path.name + ".gz.tmp")
                with gzip.open(tmp_path, "wb", compresslevel=6) as dst:
                    if gz_path.exists():
                        with gzip.open(gz_path, "rb") as prev_gz:
                            shutil.copyfileobj(prev_gz, dst)
                    with jsonl_path.open("rb") as src:
                        shutil.copyfileobj(src, dst)
                with gzip.open(tmp_path, "rb") as check:
                    while check.read(65536):
                        pass
                tmp_path.replace(gz_path)
                jsonl_path.unlink()
                compressed.append(gz_path.relative_to(self.raw_dir).as_posix())
        return compressed


class OperationalStore:
    """SQLite WAL store for market definitions, observations, trades, health events, and counters."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS collector_sessions (
                    session_id TEXT PRIMARY KEY,
                    started_at_utc TEXT NOT NULL,
                    ended_at_utc TEXT,
                    mode TEXT NOT NULL,
                    source_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    config_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS markets (
                    ticker TEXT PRIMARY KEY,
                    event_ticker TEXT,
                    title TEXT,
                    open_time TEXT,
                    close_time TEXT,
                    settlement_ts TEXT,
                    status TEXT,
                    result TEXT,
                    floor_strike_text TEXT,
                    expiration_value_text TEXT,
                    strike_type TEXT,
                    custom_strike_json TEXT,
                    price_level_structure TEXT,
                    price_ranges_json TEXT,
                    fee_multiplier TEXT,
                    rules_primary TEXT,
                    rules_secondary TEXT,
                    volume_fp TEXT,
                    open_interest_fp TEXT,
                    source_kind TEXT NOT NULL,
                    anomaly_flags_json TEXT NOT NULL,
                    first_seen_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_markets_close_time ON markets(close_time);
                CREATE INDEX IF NOT EXISTS idx_markets_source_kind ON markets(source_kind);
                CREATE INDEX IF NOT EXISTS idx_markets_result ON markets(result);

                CREATE TABLE IF NOT EXISTS minute_candles_descriptive (
                    ticker TEXT NOT NULL,
                    end_period_ts INTEGER NOT NULL,
                    end_period_utc TEXT NOT NULL,
                    yes_bid_open TEXT,
                    yes_bid_high TEXT,
                    yes_bid_low TEXT,
                    yes_bid_close TEXT,
                    yes_ask_open TEXT,
                    yes_ask_high TEXT,
                    yes_ask_low TEXT,
                    yes_ask_close TEXT,
                    price_close TEXT,
                    volume_fp TEXT,
                    open_interest_fp TEXT,
                    executable_certifiable INTEGER NOT NULL DEFAULT 0,
                    source_kind TEXT NOT NULL,
                    PRIMARY KEY (ticker, end_period_ts)
                );

                CREATE TABLE IF NOT EXISTS book_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    source_mode TEXT NOT NULL,
                    poll_sequence INTEGER,
                    requested_at_utc TEXT,
                    received_at_utc TEXT NOT NULL,
                    assembled_at_utc TEXT NOT NULL,
                    latency_ms REAL,
                    seconds_to_close REAL,
                    usable INTEGER NOT NULL,
                    crossed_book INTEGER NOT NULL,
                    degraded_gap_detected INTEGER NOT NULL,
                    exchange_ts_available INTEGER NOT NULL,
                    exchange_ts_ms INTEGER,
                    yes_bid TEXT,
                    yes_bid_size TEXT,
                    yes_ask TEXT,
                    yes_ask_size TEXT,
                    no_bid TEXT,
                    no_bid_size TEXT,
                    no_ask TEXT,
                    no_ask_size TEXT,
                    spread_yes TEXT,
                    yes_bid_depth TEXT,
                    no_bid_depth TEXT,
                    friction_yes_json TEXT,
                    friction_no_json TEXT,
                    raw_ref TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_book_obs_received ON book_observations(received_at_utc DESC);
                CREATE INDEX IF NOT EXISTS idx_book_obs_ticker_received ON book_observations(ticker, received_at_utc DESC);

                CREATE TABLE IF NOT EXISTS public_trades (
                    trade_id TEXT PRIMARY KEY,
                    ticker TEXT NOT NULL,
                    created_time TEXT NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    count_fp TEXT NOT NULL,
                    yes_price_dollars TEXT NOT NULL,
                    no_price_dollars TEXT NOT NULL,
                    taker_side TEXT,
                    taker_outcome_side TEXT,
                    taker_book_side TEXT,
                    is_block_trade INTEGER NOT NULL DEFAULT 0,
                    source_mode TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_public_trades_ticker_created ON public_trades(ticker, created_time DESC);
                CREATE INDEX IF NOT EXISTS idx_public_trades_created ON public_trades(created_time DESC);

                CREATE TABLE IF NOT EXISTS brti_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    index_id TEXT NOT NULL,
                    source_ts_ms INTEGER NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    value TEXT NOT NULL,
                    avg_60s_value TEXT,
                    avg_60s_window_size INTEGER,
                    final_15m_avg_value TEXT,
                    final_15m_window_size INTEGER,
                    channel TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    UNIQUE(index_id, source_ts_ms, channel)
                );

                CREATE TABLE IF NOT EXISTS data_health_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    created_at_utc TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    ticker TEXT,
                    message TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_health_created ON data_health_events(created_at_utc DESC);

                CREATE TABLE IF NOT EXISTS system_counters (
                    counter_name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS experiment_registry (
                    experiment_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS paper_episodes (
                    episode_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    state TEXT NOT NULL,
                    opened_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    committed_cash_usd TEXT NOT NULL,
                    realized_net_proceeds_usd TEXT NOT NULL,
                    open_quantity TEXT NOT NULL,
                    total_fees_usd TEXT NOT NULL,
                    exit_reason TEXT,
                    details_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS research_import_audit (
                    import_id TEXT PRIMARY KEY,
                    imported_at_utc TEXT NOT NULL,
                    research_dir TEXT NOT NULL,
                    manifest_verified INTEGER NOT NULL,
                    files_verified INTEGER NOT NULL,
                    summary_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    client_ip TEXT,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions(expires_at_utc);

                CREATE TABLE IF NOT EXISTS auth_login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_ip TEXT NOT NULL,
                    attempted_at_epoch INTEGER NOT NULL,
                    succeeded INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_attempts_ip_time ON auth_login_attempts(client_ip, attempted_at_epoch);

                CREATE TABLE IF NOT EXISTS paper_orders (
                    intent_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    episode_id TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    side_action TEXT NOT NULL,
                    requested_qty TEXT NOT NULL,
                    filled_qty TEXT NOT NULL DEFAULT '0',
                    limit_price TEXT,
                    state TEXT NOT NULL,
                    submitted_at_utc TEXT NOT NULL,
                    arrival_due_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS coordinator_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experiment_id TEXT NOT NULL,
                    coordinator_version TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    decision_utc TEXT NOT NULL,
                    action TEXT NOT NULL,
                    side TEXT,
                    skip_reason TEXT,
                    p_target REAL,
                    expected_net_return REAL,
                    details_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_coord_decisions_time ON coordinator_decisions(id DESC);

                CREATE TABLE IF NOT EXISTS observed_markets (
                    ticker TEXT PRIMARY KEY,
                    first_seen_utc TEXT NOT NULL,
                    trades_exported_and_pruned INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            now = utc_iso()
            for name in STATISTICAL_COUNTERS:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc)
                    VALUES (?, 0, ?)
                    """,
                    (name, now),
                )
            existing_counters = {
                r["counter_name"]: int(r["value"])
                for r in cur.execute("SELECT counter_name, value FROM system_counters").fetchall()
            }
            if "book_observations_total" not in existing_counters:
                b_tot = cur.execute("SELECT COUNT(*) FROM book_observations").fetchone()[0]
                v_tot = cur.execute("SELECT COUNT(*) FROM book_observations WHERE usable = 1").fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('book_observations_total', ?, ?)",
                    (int(b_tot), now),
                )
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('valid_books_total', ?, ?)",
                    (int(v_tot), now),
                )
            if "public_trades_total" not in existing_counters:
                t_tot = cur.execute("SELECT COUNT(*) FROM public_trades").fetchone()[0]
                cur.execute(
                    "INSERT OR IGNORE INTO system_counters (counter_name, value, updated_at_utc) VALUES ('public_trades_total', ?, ?)",
                    (int(t_tot), now),
                )
            obs_mkt_count = cur.execute("SELECT COUNT(*) FROM observed_markets").fetchone()[0]
            if obs_mkt_count == 0:
                cur.execute(
                    "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) "
                    "SELECT ticker, MIN(received_at_utc) FROM book_observations GROUP BY ticker"
                )
                cur.execute(
                    "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) "
                    "SELECT DISTINCT ticker, ? FROM public_trades",
                    (now,),
                )
                c_obs = cur.execute("SELECT COUNT(*) FROM observed_markets").fetchone()[0]
                cur.execute(
                    "UPDATE system_counters SET value = ?, updated_at_utc = ? WHERE counter_name = 'distinct_markets_observed'",
                    (int(c_obs), now),
                )
            cur.execute(
                """
                INSERT OR IGNORE INTO experiment_registry
                    (experiment_id, name, phase, status, created_at_utc, config_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "exp_000_public_collection_and_friction_audit",
                    "Phase A Public REST Collector & +3% Friction Baseline",
                    "Phase A",
                    "active_observation",
                    now,
                    json.dumps(
                        {
                            "series": "KXBTC15M",
                            "execution_mode": "paper_readonly",
                            "target_net_roi": "0.03",
                            "audit_contracts": "100",
                            "external_feeds_enabled": False,
                        }
                    ),
                    "Baseline public collection, historical audit import, and live depth/fee friction mapping. No orders placed.",
                ),
            )
            self._conn.commit()

    def start_session(self, session_id: str, mode: str, source_mode: str, config_dict: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO collector_sessions
                    (session_id, started_at_utc, mode, source_mode, status, config_json)
                VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (session_id, utc_iso(), mode, source_mode, json.dumps(config_dict)),
            )
            self._conn.commit()

    def end_session(self, session_id: str, status: str = "stopped") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE collector_sessions
                SET ended_at_utc = ?, status = ?
                WHERE session_id = ?
                """,
                (utc_iso(), status, session_id),
            )
            self._conn.commit()

    def upsert_markets(self, rows: Iterable[dict[str, Any]]) -> int:
        now = utc_iso()
        count = 0
        with self._lock:
            cur = self._conn.cursor()
            for row in rows:
                cur.execute(
                    """
                    INSERT INTO markets (
                        ticker, event_ticker, title, open_time, close_time, settlement_ts,
                        status, result, floor_strike_text, expiration_value_text, strike_type,
                        custom_strike_json, price_level_structure, price_ranges_json,
                        fee_multiplier, rules_primary, rules_secondary, volume_fp,
                        open_interest_fp, source_kind, anomaly_flags_json, first_seen_utc,
                        updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        event_ticker = COALESCE(excluded.event_ticker, markets.event_ticker),
                        title = COALESCE(excluded.title, markets.title),
                        open_time = COALESCE(excluded.open_time, markets.open_time),
                        close_time = COALESCE(excluded.close_time, markets.close_time),
                        settlement_ts = COALESCE(excluded.settlement_ts, markets.settlement_ts),
                        status = COALESCE(excluded.status, markets.status),
                        result = CASE
                            WHEN excluded.result IN ('yes', 'no') THEN excluded.result
                            ELSE markets.result
                        END,
                        floor_strike_text = COALESCE(excluded.floor_strike_text, markets.floor_strike_text),
                        expiration_value_text = CASE
                            WHEN excluded.expiration_value_text IS NOT NULL AND excluded.expiration_value_text != ''
                                THEN excluded.expiration_value_text
                            ELSE markets.expiration_value_text
                        END,
                        strike_type = COALESCE(excluded.strike_type, markets.strike_type),
                        custom_strike_json = COALESCE(excluded.custom_strike_json, markets.custom_strike_json),
                        price_level_structure = COALESCE(excluded.price_level_structure, markets.price_level_structure),
                        price_ranges_json = COALESCE(excluded.price_ranges_json, markets.price_ranges_json),
                        fee_multiplier = COALESCE(excluded.fee_multiplier, markets.fee_multiplier),
                        rules_primary = COALESCE(excluded.rules_primary, markets.rules_primary),
                        rules_secondary = COALESCE(excluded.rules_secondary, markets.rules_secondary),
                        volume_fp = COALESCE(excluded.volume_fp, markets.volume_fp),
                        open_interest_fp = COALESCE(excluded.open_interest_fp, markets.open_interest_fp),
                        source_kind = CASE
                            WHEN markets.source_kind = 'live_collector' OR excluded.source_kind = 'live_collector'
                                THEN 'live_collector'
                            ELSE excluded.source_kind
                        END,
                        anomaly_flags_json = excluded.anomaly_flags_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        row["ticker"],
                        row.get("event_ticker"),
                        row.get("title"),
                        row.get("open_time"),
                        row.get("close_time"),
                        row.get("settlement_ts"),
                        row.get("status"),
                        row.get("result"),
                        row.get("floor_strike_text"),
                        row.get("expiration_value_text"),
                        row.get("strike_type"),
                        row.get("custom_strike_json"),
                        row.get("price_level_structure"),
                        row.get("price_ranges_json"),
                        row.get("fee_multiplier", "1"),
                        row.get("rules_primary"),
                        row.get("rules_secondary"),
                        row.get("volume_fp"),
                        row.get("open_interest_fp"),
                        row.get("source_kind", "live_collector"),
                        row.get("anomaly_flags_json", "[]"),
                        row.get("first_seen_utc", now),
                        now,
                    ),
                )
                count += 1
            self._conn.commit()
        return count

    def _record_observed_market(self, cur: sqlite3.Cursor, ticker: str, seen_utc: str) -> None:
        cur.execute(
            "INSERT OR IGNORE INTO observed_markets (ticker, first_seen_utc) VALUES (?, ?)",
            (ticker, seen_utc),
        )
        if cur.rowcount > 0:
            cur.execute(
                "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'distinct_markets_observed'",
                (seen_utc,),
            )

    def insert_minute_candles(self, rows: Iterable[dict[str, Any]]) -> int:
        count = 0
        with self._lock:
            cur = self._conn.cursor()
            for row in rows:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO minute_candles_descriptive (
                        ticker, end_period_ts, end_period_utc,
                        yes_bid_open, yes_bid_high, yes_bid_low, yes_bid_close,
                        yes_ask_open, yes_ask_high, yes_ask_low, yes_ask_close,
                        price_close, volume_fp, open_interest_fp,
                        executable_certifiable, source_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        row["ticker"],
                        row["end_period_ts"],
                        row["end_period_utc"],
                        row.get("yes_bid_open"),
                        row.get("yes_bid_high"),
                        row.get("yes_bid_low"),
                        row.get("yes_bid_close"),
                        row.get("yes_ask_open"),
                        row.get("yes_ask_high"),
                        row.get("yes_ask_low"),
                        row.get("yes_ask_close"),
                        row.get("price_close"),
                        row.get("volume_fp"),
                        row.get("open_interest_fp"),
                        row.get("source_kind", "historical_package"),
                    ),
                )
                count += cur.rowcount
            self._conn.commit()
        return count

    def insert_book_observation(self, obs: dict[str, Any]) -> int:
        now = utc_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO book_observations (
                    session_id, ticker, source_mode, poll_sequence,
                    requested_at_utc, received_at_utc, assembled_at_utc, latency_ms, seconds_to_close,
                    usable, crossed_book, degraded_gap_detected, exchange_ts_available, exchange_ts_ms,
                    yes_bid, yes_bid_size, yes_ask, yes_ask_size,
                    no_bid, no_bid_size, no_ask, no_ask_size,
                    spread_yes, yes_bid_depth, no_bid_depth,
                    friction_yes_json, friction_no_json, raw_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    obs["session_id"],
                    obs["ticker"],
                    obs["source_mode"],
                    obs.get("poll_sequence"),
                    obs.get("requested_at_utc"),
                    obs["received_at_utc"],
                    obs["assembled_at_utc"],
                    obs.get("latency_ms"),
                    obs.get("seconds_to_close"),
                    int(bool(obs["usable"])),
                    int(bool(obs["crossed_book"])),
                    int(bool(obs["degraded_gap_detected"])),
                    int(bool(obs["exchange_ts_available"])),
                    obs.get("exchange_ts_ms"),
                    obs.get("yes_bid"),
                    obs.get("yes_bid_size"),
                    obs.get("yes_ask"),
                    obs.get("yes_ask_size"),
                    obs.get("no_bid"),
                    obs.get("no_bid_size"),
                    obs.get("no_ask"),
                    obs.get("no_ask_size"),
                    obs.get("spread_yes"),
                    obs.get("yes_bid_depth"),
                    obs.get("no_bid_depth"),
                    json.dumps(obs.get("friction_yes")) if obs.get("friction_yes") is not None else None,
                    json.dumps(obs.get("friction_no")) if obs.get("friction_no") is not None else None,
                    obs.get("raw_ref"),
                ),
            )
            obs_id = cur.lastrowid
            self._record_observed_market(cur, obs["ticker"], now)
            cur.execute(
                "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'book_observations_total'",
                (now,),
            )
            if obs["usable"]:
                cur.execute(
                    "UPDATE system_counters SET value = value + 1, updated_at_utc = ? WHERE counter_name = 'valid_books_total'",
                    (now,),
                )
            self._conn.commit()
            return int(obs_id)

    def insert_public_trades(self, trades: Iterable[dict[str, Any]], source_mode: str = "rest_trades") -> int:
        received = utc_iso()
        inserted = 0
        tickers_in_batch: set[str] = set()
        with self._lock:
            cur = self._conn.cursor()
            for trade in trades:
                tickers_in_batch.add(trade["ticker"])
                cur.execute(
                    """
                    INSERT OR IGNORE INTO public_trades (
                        trade_id, ticker, created_time, received_at_utc,
                        count_fp, yes_price_dollars, no_price_dollars,
                        taker_side, taker_outcome_side, taker_book_side,
                        is_block_trade, source_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade["trade_id"],
                        trade["ticker"],
                        trade["created_time"],
                        trade.get("received_at_utc", received),
                        str(trade["count_fp"]),
                        str(trade["yes_price_dollars"]),
                        str(trade["no_price_dollars"]),
                        trade.get("taker_side"),
                        trade.get("taker_outcome_side"),
                        trade.get("taker_book_side"),
                        int(bool(trade.get("is_block_trade", False))),
                        source_mode,
                    ),
                )
                inserted += cur.rowcount
            for tkr in tickers_in_batch:
                self._record_observed_market(cur, tkr, received)
            if inserted > 0:
                cur.execute(
                    "UPDATE system_counters SET value = value + ?, updated_at_utc = ? WHERE counter_name = 'public_trades_total'",
                    (inserted, received),
                )
            self._conn.commit()
        return inserted

    def insert_brti_observation(self, obs: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO brti_observations (
                    index_id, source_ts_ms, received_at_utc, value,
                    avg_60s_value, avg_60s_window_size,
                    final_15m_avg_value, final_15m_window_size,
                    channel, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    obs["index_id"],
                    obs["source_ts_ms"],
                    obs.get("received_at_utc", utc_iso()),
                    obs["value"],
                    obs.get("avg_60s_value"),
                    obs.get("avg_60s_window_size"),
                    obs.get("final_15m_avg_value"),
                    obs.get("final_15m_window_size"),
                    obs["channel"],
                    json.dumps(obs.get("raw", {})),
                ),
            )
            self._conn.commit()

    def get_latest_brti_observation(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT index_id, source_ts_ms, received_at_utc, value,
                       avg_60s_value, avg_60s_window_size,
                       final_15m_avg_value, final_15m_window_size, channel
                FROM brti_observations
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row is not None else None

    def record_health_event(
        self,
        *,
        session_id: str | None,
        severity: str,
        event_type: str,
        source: str,
        message: str,
        ticker: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO data_health_events (
                    session_id, created_at_utc, severity, event_type, source, ticker, message, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    utc_iso(),
                    severity,
                    event_type,
                    source,
                    ticker,
                    message,
                    json.dumps(details or {}),
                ),
            )
            self._conn.commit()

    def record_import_audit(
        self,
        *,
        import_id: str,
        research_dir: str,
        manifest_verified: bool,
        files_verified: int,
        summary: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO research_import_audit
                    (import_id, imported_at_utc, research_dir, manifest_verified, files_verified, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    utc_iso(),
                    research_dir,
                    int(manifest_verified),
                    files_verified,
                    json.dumps(summary),
                ),
            )
            self._conn.commit()

    def get_latest_import_audit(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM research_import_audit ORDER BY imported_at_utc DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            return {
                "import_id": row["import_id"],
                "imported_at_utc": row["imported_at_utc"],
                "research_dir": row["research_dir"],
                "manifest_verified": bool(row["manifest_verified"]),
                "files_verified": row["files_verified"],
                "summary": json.loads(row["summary_json"]),
            }

    def get_counters(self) -> dict[str, int]:
        placeholders = ",".join("?" for _ in STATISTICAL_COUNTERS)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT counter_name, value FROM system_counters WHERE counter_name IN ({placeholders})",
                STATISTICAL_COUNTERS,
            ).fetchall()
            return {row["counter_name"]: int(row["value"]) for row in rows}

    def ping(self) -> bool:
        """Fast O(1) liveness check without full-table scans."""
        with self._lock:
            self._conn.execute("SELECT 1").fetchone()
            return True

    def get_recent_book_observations(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM book_observations ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["friction_yes"] = json.loads(item.pop("friction_yes_json")) if item.get("friction_yes_json") else None
                item["friction_no"] = json.loads(item.pop("friction_no_json")) if item.get("friction_no_json") else None
                out.append(item)
            return out

    def get_recent_trades(self, ticker: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            if ticker:
                rows = self._conn.execute(
                    "SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time DESC LIMIT ?",
                    (ticker, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM public_trades ORDER BY created_time DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_health_events(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM data_health_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(item)
            return out

    def get_market(self, ticker: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM markets WHERE ticker = ?", (ticker,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["price_ranges"] = json.loads(item["price_ranges_json"]) if item.get("price_ranges_json") else None
            item["anomaly_flags"] = json.loads(item["anomaly_flags_json"]) if item.get("anomaly_flags_json") else []
            return item

    def get_recent_settled_markets(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ticker, open_time, close_time, settlement_ts, result,
                       floor_strike_text, expiration_value_text, volume_fp, source_kind, anomaly_flags_json
                FROM markets
                WHERE result IN ('yes', 'no')
                ORDER BY close_time DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_db_stats(self) -> dict[str, Any]:
        with self._lock:
            markets_total = self._conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
            markets_hist = self._conn.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'historical_package'"
            ).fetchone()[0]
            markets_live = self._conn.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'live_collector'"
            ).fetchone()[0]
            markets_live_settled = self._conn.execute(
                "SELECT COUNT(*) FROM markets WHERE source_kind = 'live_collector' AND result IN ('yes', 'no')"
            ).fetchone()[0]
            candles_total = self._conn.execute("SELECT COUNT(*) FROM minute_candles_descriptive").fetchone()[0]
            lifetime_rows = {
                r["counter_name"]: int(r["value"])
                for r in self._conn.execute(
                    "SELECT counter_name, value FROM system_counters WHERE counter_name IN ('book_observations_total', 'valid_books_total', 'public_trades_total')"
                ).fetchall()
            }
            books_total = lifetime_rows.get("book_observations_total", 0)
            valid_books_total = lifetime_rows.get("valid_books_total", 0)
            trades_total = lifetime_rows.get("public_trades_total", 0)
            brti_total = self._conn.execute("SELECT COUNT(*) FROM brti_observations").fetchone()[0]
            health_errors = self._conn.execute(
                "SELECT COUNT(*) FROM data_health_events WHERE severity IN ('error', 'warning')"
            ).fetchone()[0]
            sessions_total = self._conn.execute("SELECT COUNT(*) FROM collector_sessions").fetchone()[0]
            experiments = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT experiment_id, name, phase, status, created_at_utc FROM experiment_registry ORDER BY created_at_utc"
                ).fetchall()
            ]
            lat_rows = self._conn.execute(
                "SELECT latency_ms FROM book_observations WHERE latency_ms IS NOT NULL ORDER BY id DESC LIMIT 200"
            ).fetchall()
            latencies = sorted(float(r[0]) for r in lat_rows)
            median_lat = latencies[len(latencies) // 2] if latencies else None
            max_lat = max(latencies) if latencies else None
            return {
                "markets_total": int(markets_total),
                "markets_historical_package": int(markets_hist),
                "markets_live_collector": int(markets_live),
                "markets_live_settled": int(markets_live_settled),
                "minute_candles_descriptive_total": int(candles_total),
                "book_observations_total": int(books_total),
                "valid_books_total": int(valid_books_total),
                "public_trades_total": int(trades_total),
                "brti_observations_total": int(brti_total),
                "health_warnings_and_errors_total": int(health_errors),
                "collector_sessions_total": int(sessions_total),
                "recent_200_book_latency_ms_median": round(median_lat, 2) if median_lat is not None else None,
                "recent_200_book_latency_ms_max": round(max_lat, 2) if max_lat is not None else None,
                "experiments": experiments,
            }

    def get_observed_market_tickers(self) -> list[str]:
        """Return distinct tickers present in live book_observations or public_trades (O(1) table scan)."""
        with self._lock:
            rows = self._conn.execute("SELECT ticker FROM observed_markets ORDER BY ticker").fetchall()
            return [str(r[0]) for r in rows]

    def get_closed_observed_tickers(self, closed_before_utc: str) -> list[str]:
        """Return observed tickers whose close_time <= closed_before_utc."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.ticker
                FROM observed_markets o
                JOIN markets m ON m.ticker = o.ticker
                WHERE m.close_time IS NOT NULL
                  AND m.close_time <= ?
                ORDER BY m.close_time
                """,
                (closed_before_utc,),
            ).fetchall()
            return [str(r[0]) for r in rows]

    def get_pruned_trade_tickers(self) -> set[str]:
        """Return observed tickers whose trades are already verified in Parquet and pruned from SQLite."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ticker FROM observed_markets WHERE trades_exported_and_pruned = 1"
            ).fetchall()
            return {str(r[0]) for r in rows}

    def prune_exported_market_trades(self, ticker: str) -> int:
        """Delete closed market's trades from SQLite once verified in Parquet without altering lifetime totals."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM public_trades WHERE ticker = ?", (ticker,))
            deleted = cur.rowcount
            cur.execute(
                "UPDATE observed_markets SET trades_exported_and_pruned = 1 WHERE ticker = ?",
                (ticker,),
            )
            self._conn.commit()
            return int(deleted)

    def iter_market_book_observations(self, ticker: str) -> list[dict[str, Any]]:
        """Return all raw book_observations rows for one market ticker."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM book_observations WHERE ticker = ? ORDER BY id ASC",
                (ticker,),
            ).fetchall()
            return [dict(r) for r in rows]

    def iter_market_public_trades(self, ticker: str) -> list[dict[str, Any]]:
        """Return all raw public_trades rows for one market ticker."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM public_trades WHERE ticker = ? ORDER BY created_time ASC, trade_id ASC",
                (ticker,),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_auth_session(
        self,
        *,
        session_token_hash: str,
        username: str,
        csrf_token: str,
        created_at_utc: str,
        expires_at_utc: str,
        client_ip: str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_sessions (
                    session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip, revoked
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip),
            )
            self._conn.commit()

    def get_valid_auth_session(self, session_token_hash: str, now_utc: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT session_token_hash, username, csrf_token, created_at_utc, expires_at_utc, client_ip
                FROM auth_sessions
                WHERE session_token_hash = ? AND revoked = 0 AND expires_at_utc > ?
                """,
                (session_token_hash, now_utc),
            ).fetchone()
            return dict(row) if row else None

    def revoke_auth_session(self, session_token_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE auth_sessions SET revoked = 1 WHERE session_token_hash = ?",
                (session_token_hash,),
            )
            self._conn.commit()

    def record_login_attempt(self, *, client_ip: str, attempted_at_epoch: int, succeeded: bool) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_login_attempts (client_ip, attempted_at_epoch, succeeded)
                VALUES (?, ?, ?)
                """,
                (client_ip, attempted_at_epoch, int(succeeded)),
            )
            self._conn.commit()

    def count_recent_failed_logins(self, client_ip: str, since_epoch: int) -> int:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) FROM auth_login_attempts
                WHERE client_ip = ? AND attempted_at_epoch >= ? AND succeeded = 0
                """,
                (client_ip, since_epoch),
            ).fetchone()
            return int(row[0]) if row else 0

    def increment_counter(self, counter_name: str, delta: int = 1) -> None:
        if delta == 0:
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE system_counters
                SET value = value + ?, updated_at_utc = ?
                WHERE counter_name = ?
                """,
                (delta, utc_iso(), counter_name),
            )
            self._conn.commit()

    def register_experiment(
        self,
        *,
        experiment_id: str,
        name: str,
        phase: str,
        status: str,
        config_dict: dict[str, Any],
        notes: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO experiment_registry
                    (experiment_id, name, phase, status, created_at_utc, config_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    name = excluded.name,
                    phase = excluded.phase,
                    status = excluded.status,
                    config_json = excluded.config_json,
                    notes = excluded.notes
                """,
                (experiment_id, name, phase, status, utc_iso(), json.dumps(config_dict), notes),
            )
            self._conn.commit()

    def get_episode_counts_by_ticker(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ticker, COUNT(*) AS cnt FROM paper_episodes GROUP BY ticker"
            ).fetchall()
            return {str(r["ticker"]): int(r["cnt"]) for r in rows}

    def upsert_paper_order(self, order: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO paper_orders (
                    intent_id, experiment_id, episode_id, ticker, side, side_action,
                    requested_qty, filled_qty, limit_price, state,
                    submitted_at_utc, arrival_due_utc, updated_at_utc, reason, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    filled_qty = excluded.filled_qty,
                    state = excluded.state,
                    updated_at_utc = excluded.updated_at_utc,
                    details_json = excluded.details_json
                """,
                (
                    order["intent_id"],
                    order["experiment_id"],
                    order["episode_id"],
                    order["ticker"],
                    order["side"],
                    order["side_action"],
                    order["requested_qty"],
                    order["filled_qty"],
                    order.get("limit_price"),
                    order["state"],
                    order["submitted_at_utc"],
                    order["arrival_due_utc"],
                    order["updated_at_utc"],
                    order["reason"],
                    json.dumps(order.get("details", {})),
                ),
            )
            self._conn.commit()

    def upsert_paper_episode(self, ep: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO paper_episodes (
                    episode_id, experiment_id, ticker, side, state,
                    opened_at_utc, closed_at_utc, committed_cash_usd,
                    realized_net_proceeds_usd, open_quantity, total_fees_usd,
                    exit_reason, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    state = excluded.state,
                    closed_at_utc = excluded.closed_at_utc,
                    committed_cash_usd = excluded.committed_cash_usd,
                    realized_net_proceeds_usd = excluded.realized_net_proceeds_usd,
                    open_quantity = excluded.open_quantity,
                    total_fees_usd = excluded.total_fees_usd,
                    exit_reason = excluded.exit_reason,
                    details_json = excluded.details_json
                """,
                (
                    ep["episode_id"],
                    ep["experiment_id"],
                    ep["ticker"],
                    ep["side"],
                    ep["state"],
                    ep["opened_at_utc"],
                    ep.get("closed_at_utc"),
                    ep["committed_cash_usd"],
                    ep["realized_net_proceeds_usd"],
                    ep["open_quantity"],
                    ep["total_fees_usd"],
                    ep.get("exit_reason"),
                    json.dumps(ep.get("details", {})),
                ),
            )
            self._conn.commit()

    def get_recent_paper_episodes(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM paper_episodes ORDER BY opened_at_utc DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(item)
            return out

    def insert_coordinator_decision(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO coordinator_decisions (
                    experiment_id, coordinator_version, ticker, decision_utc,
                    action, side, skip_reason, p_target, expected_net_return, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["experiment_id"],
                    row["coordinator_version"],
                    row["ticker"],
                    row["decision_utc"],
                    row["action"],
                    row.get("side"),
                    row.get("skip_reason"),
                    row.get("p_target"),
                    row.get("expected_net_return"),
                    json.dumps(row.get("details", {})),
                ),
            )
            self._conn.commit()

    def get_recent_coordinator_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM coordinator_decisions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["details"] = json.loads(item.pop("details_json"))
                out.append(item)
            return out

    def get_recent_settled_for_features(self, before_utc: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ticker, open_time, close_time, settlement_ts, result
                FROM markets
                WHERE close_time IS NOT NULL AND close_time <= ?
                ORDER BY close_time DESC
                LIMIT ?
                """,
                (before_utc, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def iter_table_rows(self, table: str) -> list[dict[str, Any]]:
        allowed = {
            "markets",
            "minute_candles_descriptive",
            "book_observations",
            "public_trades",
        }
        if table not in allowed:
            raise ValueError(f"Unsupported export table: {table!r}")
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM {table}").fetchall()
            return [dict(r) for r in rows]
