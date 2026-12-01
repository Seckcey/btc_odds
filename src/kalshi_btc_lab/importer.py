"""Idempotent importer and coverage auditor for Kalshi_Bitcoin_Research.zip provenance."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

from .analytics import ParquetAnalytics
from .config import ALLOWED_SERIES
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso

STUDY_START = datetime(2026, 4, 1, tzinfo=timezone.utc)
STUDY_END = datetime(2026, 12, 1, tzinfo=timezone.utc)
INTERVAL = timedelta(seconds=900)


def _parse_decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        dec = Decimal(str(value).replace(",", "").replace("$", "").strip())
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def verify_package_manifest(research_dir: Path) -> tuple[bool, int]:
    """Verify every file listed in PACKAGE_MANIFEST.json against size and SHA-256."""
    manifest_path = research_dir / "PACKAGE_MANIFEST.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing PACKAGE_MANIFEST.json in {research_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files", [])
    verified = 0
    for entry in files:
        target = research_dir / entry["path"]
        if not target.exists():
            raise FileNotFoundError(f"Missing manifest file: {target}")
        data = target.read_bytes()
        if len(data) != entry["size_bytes"]:
            raise RuntimeError(
                f"Size mismatch for {entry['path']}: expected {entry['size_bytes']}, got {len(data)}"
            )
        digest = hashlib.sha256(data).hexdigest()
        if digest != entry["sha256"]:
            raise RuntimeError(
                f"SHA-256 mismatch for {entry['path']}: expected {entry['sha256']}, got {digest}"
            )
        verified += 1
    return True, verified


def analyze_market_anomalies(row: dict[str, Any]) -> list[str]:
    """Flag metadata defects and scale anomalies without silently altering source values."""
    flags: list[str] = []
    open_dt = parse_utc(row.get("open_time"))
    close_dt = parse_utc(row.get("close_time"))
    settlement_dt = parse_utc(row.get("settlement_ts"))
    if open_dt is None or close_dt is None:
        flags.append("missing_open_or_close_time")
    elif close_dt - open_dt != INTERVAL:
        flags.append("non_15m_duration")
    if settlement_dt is None and row.get("result") in ("yes", "no"):
        flags.append("missing_settlement_ts")

    floor_dec = _parse_decimal(row.get("floor_strike"))
    exp_dec = _parse_decimal(row.get("expiration_value"))
    if floor_dec is None or exp_dec is None:
        flags.append("missing_numeric_strike_or_expiration")
    else:
        if not (Decimal("500") <= floor_dec <= Decimal("2000000") and Decimal("500") <= exp_dec <= Decimal("2000000")):
            flags.append("strike_scale_outlier")
        elif floor_dec != 0:
            ratio = exp_dec / floor_dec
            if not (Decimal("0.5") <= ratio <= Decimal("2.0")):
                flags.append("expiration_strike_ratio_outlier")

        strike_type = row.get("strike_type") or ""
        result = row.get("result")
        if result in ("yes", "no") and strike_type in {"greater_or_equal", "greater", "less_or_equal", "less"}:
            expected_yes = {
                "greater_or_equal": exp_dec >= floor_dec,
                "greater": exp_dec > floor_dec,
                "less_or_equal": exp_dec <= floor_dec,
                "less": exp_dec < floor_dec,
            }[strike_type]
            if (result == "yes") != expected_yes:
                flags.append("comparator_result_mismatch")
    return flags


def market_payload_to_row(
    raw_market: dict[str, Any],
    *,
    source_kind: str,
    fee_multiplier: str = "1",
) -> dict[str, Any]:
    """Normalize a Kalshi market JSON object into an OperationalStore markets row."""
    flags = analyze_market_anomalies(raw_market)
    floor_raw = raw_market.get("floor_strike")
    exp_raw = raw_market.get("expiration_value")
    return {
        "ticker": raw_market["ticker"],
        "event_ticker": raw_market.get("event_ticker"),
        "title": raw_market.get("title"),
        "open_time": raw_market.get("open_time"),
        "close_time": raw_market.get("close_time"),
        "settlement_ts": raw_market.get("settlement_ts"),
        "status": raw_market.get("status"),
        "result": raw_market.get("result"),
        "floor_strike_text": None if floor_raw in (None, "") else str(floor_raw),
        "expiration_value_text": None if exp_raw in (None, "") else str(exp_raw),
        "strike_type": raw_market.get("strike_type"),
        "custom_strike_json": (
            json.dumps(raw_market["custom_strike"]) if raw_market.get("custom_strike") is not None else None
        ),
        "price_level_structure": raw_market.get("price_level_structure"),
        "price_ranges_json": (
            json.dumps(raw_market["price_ranges"]) if raw_market.get("price_ranges") is not None else None
        ),
        "fee_multiplier": fee_multiplier,
        "rules_primary": raw_market.get("rules_primary"),
        "rules_secondary": raw_market.get("rules_secondary"),
        "volume_fp": None if raw_market.get("volume_fp") in (None, "") else str(raw_market.get("volume_fp")),
        "open_interest_fp": (
            None if raw_market.get("open_interest_fp") in (None, "") else str(raw_market.get("open_interest_fp"))
        ),
        "source_kind": source_kind,
        "anomaly_flags_json": json.dumps(flags),
    }


def build_historical_coverage_audit(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compute exact Apr-Nov 2026 coverage gaps and flagged anomalies from settled market records."""
    study_rows: list[tuple[datetime, dict[str, Any], list[str]]] = []
    for rec in records.values():
        close_dt = parse_utc(rec.get("close_time"))
        if close_dt is not None and STUDY_START <= close_dt < STUDY_END and rec.get("result") in ("yes", "no"):
            study_rows.append((close_dt, rec, analyze_market_anomalies(rec)))
    study_rows.sort(key=lambda item: (item[0], item[1]["ticker"]))

    unique_closes = sorted({dt for dt, _, _ in study_rows})
    expected_count = int((STUDY_END - STUDY_START) / INTERVAL)
    expected_slots = {STUDY_START + i * INTERVAL for i in range(expected_count)}
    missing_slots = sorted(expected_slots - set(unique_closes))
    gaps = [
        {
            "previous_close": a.isoformat(),
            "next_close": b.isoformat(),
            "missing_15m_slots_between": int((b - a) / INTERVAL) - 1,
        }
        for a, b in zip(unique_closes, unique_closes[1:])
        if b - a > INTERVAL
    ]

    anomaly_counts = Counter()
    monthly = defaultdict(lambda: {"rows": 0, "yes": 0, "no": 0})
    lags: list[float] = []
    for close_dt, rec, flags in study_rows:
        mkey = close_dt.strftime("%Y-%m")
        monthly[mkey]["rows"] += 1
        monthly[mkey][rec["result"]] += 1
        for flag in flags:
            anomaly_counts[flag] += 1
        settle_dt = parse_utc(rec.get("settlement_ts"))
        if settle_dt is not None:
            lags.append((settle_dt - close_dt).total_seconds())
    lags.sort()

    return {
        "total_unique_settled_records": len(records),
        "study_window_start_utc": STUDY_START.isoformat(),
        "study_window_end_exclusive_utc": STUDY_END.isoformat(),
        "expected_15m_slots": expected_count,
        "study_rows": len(study_rows),
        "missing_grid_slots": len(missing_slots),
        "gap_runs": len(gaps),
        "gaps_sample": gaps[:10],
        "anomaly_counts": dict(anomaly_counts),
        "monthly_counts": dict(sorted(monthly.items())),
        "settlement_lag_seconds": (
            {
                "n": len(lags),
                "min": round(lags[0], 3),
                "median": round(lags[len(lags) // 2], 3),
                "max": round(lags[-1], 3),
            }
            if lags
            else None
        ),
    }


def import_research_package(
    research_dir: Path,
    store: OperationalStore,
    parquet_analytics: ParquetAnalytics | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Import historical Kalshi KXBTC15M datasets into SQLite + Parquet with full provenance."""
    existing = store.get_latest_import_audit()
    if existing and not force and existing.get("manifest_verified"):
        stats = store.get_db_stats()
        expected_markets = existing["summary"].get("total_unique_settled_records", 0)
        expected_candles = existing["summary"].get("minute_candles_in_window_imported", 0)
        if stats["markets_historical_package"] >= expected_markets and stats["minute_candles_descriptive_total"] >= expected_candles:
            return {
                "status": "already_imported",
                "imported_at_utc": existing["imported_at_utc"],
                **existing["summary"],
            }

    manifest_ok, files_verified = verify_package_manifest(research_dir)
    records: dict[str, dict[str, Any]] = {}
    for gz_name in ("markets.jsonl.gz", "historical_markets.jsonl.gz"):
        gz_path = research_dir / "data" / gz_name
        with gzip.open(gz_path, "rt", encoding="utf-8") as handle:
            for line in handle:
                page = json.loads(line)
                for mkt in page.get("response", {}).get("markets", []):
                    ticker = str(mkt.get("ticker", ""))
                    if not ticker.startswith(ALLOWED_SERIES + "-"):
                        raise RuntimeError(f"Unexpected non-{ALLOWED_SERIES} ticker in {gz_name}: {ticker}")
                    if ticker in records and records[ticker].get("result") != mkt.get("result"):
                        raise RuntimeError(f"Conflicting settlement result for {ticker}")
                    records[ticker] = mkt

    normalized_markets = [
        market_payload_to_row(m, source_kind="historical_package", fee_multiplier="1")
        for m in records.values()
    ]
    markets_upserted = store.upsert_markets(normalized_markets)

    # Import minute candles as strictly descriptive (executable_certifiable=0)
    candle_rows: list[dict[str, Any]] = []
    candle_markets: set[str] = set()
    candles_path = research_dir / "data" / "recent_minute_paths.jsonl.gz"
    with gzip.open(candles_path, "rt", encoding="utf-8") as handle:
        for line in handle:
            batch = json.loads(line)
            for item in batch.get("response", {}).get("markets", []):
                ticker = item["market_ticker"]
                mkt = records.get(ticker)
                if not mkt:
                    continue
                open_dt = parse_utc(mkt.get("open_time"))
                close_dt = parse_utc(mkt.get("close_time"))
                if open_dt is None or close_dt is None:
                    continue
                open_ts = int(open_dt.timestamp())
                close_ts = int(close_dt.timestamp())
                for c in item.get("candlesticks", []):
                    end_ts = int(c["end_period_ts"])
                    if open_ts < end_ts <= close_ts:
                        candle_markets.add(ticker)
                        yb = c.get("yes_bid") or {}
                        ya = c.get("yes_ask") or {}
                        pr = c.get("price") or {}
                        candle_rows.append(
                            {
                                "ticker": ticker,
                                "end_period_ts": end_ts,
                                "end_period_utc": utc_iso(datetime.fromtimestamp(end_ts, tz=timezone.utc)),
                                "yes_bid_open": yb.get("open_dollars"),
                                "yes_bid_high": yb.get("high_dollars"),
                                "yes_bid_low": yb.get("low_dollars"),
                                "yes_bid_close": yb.get("close_dollars"),
                                "yes_ask_open": ya.get("open_dollars"),
                                "yes_ask_high": ya.get("high_dollars"),
                                "yes_ask_low": ya.get("low_dollars"),
                                "yes_ask_close": ya.get("close_dollars"),
                                "price_close": pr.get("close_dollars"),
                                "volume_fp": c.get("volume_fp"),
                                "open_interest_fp": c.get("open_interest_fp"),
                                "source_kind": "historical_package",
                            }
                        )
    candles_inserted = store.insert_minute_candles(candle_rows)

    # Audit the stopped live sample without importing legacy Coinbase rows
    excluded_legacy_coinbase_rows = 0
    sample_obs_path = research_dir / "results" / "live_sample" / "observations.jsonl"
    if sample_obs_path.exists():
        with sample_obs_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                rec = json.loads(line)
                if "coinbase_proxy_request" in rec:
                    excluded_legacy_coinbase_rows += 1

    audit = build_historical_coverage_audit(records)
    audit.update(
        {
            "markets_upserted": markets_upserted,
            "minute_candle_markets": len(candle_markets),
            "minute_candles_in_window_rows": len(candle_rows),
            "minute_candles_newly_inserted": candles_inserted,
            "minute_candles_in_window_imported": len(candle_rows),
            "excluded_legacy_coinbase_rows": excluded_legacy_coinbase_rows,
            "limitations": [
                "Settled metadata is not an 8-month L2 order-book archive.",
                "Minute candles are descriptive only (executable_certifiable=0); they cannot prove intraminute depth, ordering, or fills.",
                "Legacy Coinbase proxy rows from the pre-scope-revision sample are explicitly excluded.",
            ],
        }
    )

    store.record_import_audit(
        import_id="kalshi_bitcoin_research_2026_11_30",
        research_dir=str(research_dir),
        manifest_verified=manifest_ok,
        files_verified=files_verified,
        summary=audit,
    )
    store.record_health_event(
        session_id=None,
        severity="info",
        event_type="research_package_imported",
        source="importer",
        message=(
            f"Verified {files_verified} manifest files; imported {markets_upserted} settled markets and "
            f"{len(candle_rows)} descriptive minute candles; excluded {excluded_legacy_coinbase_rows} legacy Coinbase proxy rows."
        ),
        details={"audit_counts": audit["anomaly_counts"], "missing_grid_slots": audit["missing_grid_slots"]},
    )

    if parquet_analytics is not None:
        parquet_analytics.export_all(store)

    return {"status": "imported", "files_verified": files_verified, **audit}
