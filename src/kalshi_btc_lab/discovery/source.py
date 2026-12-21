"""Bounded reads of closed practice rounds. Keep all SQLite cursors short-lived."""
from contextlib import closing
from datetime import timedelta
import gzip
import json
from pathlib import Path
import sqlite3
import zlib

from ..lab_plan import PERIOD
from ..quiet_worker import TICKER
from ..time_utils import parse_utc, utc_iso

READERS = ("quiet", "trials")


class Unusable(ValueError):
    """The round has no reliable result. Only fixed messages go in the report."""


def reader(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def screen(root, start, count):
    end = start + PERIOD * count
    with closing(reader(root / "state/kalshi_lab.sqlite3")) as db:
        rows = db.execute(
            "SELECT ticker,open_time,close_time,price_ranges_json,status,result,settlement_ts "
            "FROM markets WHERE open_time>=? AND open_time<? ORDER BY open_time LIMIT ?",
            (utc_iso(start)[:19], utc_iso(end)[:19], 2 * count + 1)).fetchall()
    overflow = len(rows) > 2 * count
    by_open = {}
    for row in rows:
        by_open.setdefault(parse_utc(row["open_time"]), []).append(dict(row))
    observations = {}
    marks = ",".join("?" for _ in rows)
    for group in READERS:
        with closing(reader(root / group / "observations.sqlite3")) as db:
            observations[group] = {r["ticker"]: dict(r) for r in db.execute(
                "SELECT ticker,samples,gaps,pause,partial,delayed,reconnects FROM rounds "
                f"WHERE ticker IN ({marks})", [r["ticker"] for r in rows])}
    results = []
    for i in range(count):
        opened = start + i * PERIOD
        # A truncated calendar cannot prove uniqueness. Resolve affected windows
        # individually, bounding even a corrupt calendar to three rows per lookup.
        if overflow and count > 1:
            results.extend(screen(root, opened, 1))
            continue
        matches = [] if overflow else by_open.get(opened, [])
        market = matches[0] if len(matches) == 1 else {}
        reasons, stats = [], {}
        ticker = market.get("ticker", "")
        if not TICKER.fullmatch(ticker) or parse_utc(market.get("close_time")) != opened + PERIOD:
            reasons.append("Missing or ambiguous market")
        else:
            for group, indexed in observations.items():
                row = indexed.get(ticker)
                if not row or any(row[k] is None for k in ("samples", "partial", "gaps", "pause")):
                    reasons.append(group + " missing")
                    continue
                stats[group] = row
                for invalid, reason in [(row["partial"] != 0, " partial"),
                                        (row["samples"] <= 0, " no samples"),
                                        (row["gaps"] != 0, " gap"),
                                        (not 0 <= row["pause"] < 5, " pause ≥5s")]:
                    if invalid:
                        reasons.append(group + reason)
        shared = all(stats.get(k, {}).get("pause", 0) >= 5 for k in READERS)
        results.append(dict(open=utc_iso(opened), market=market, stats=stats,
                            reasons=reasons, shared=shared))
    return results


def first_delay(root, item):
    """Cheap diagnostic for failed rounds. No invented quotes or revised scores."""
    if not item["shared"]:
        return None
    try:
        row = next(records(root, item["market"]))
        return round((parse_utc(row["received_at_utc"]) - parse_utc(item["open"])).total_seconds(), 3)
    except (StopIteration, OSError, EOFError, ValueError, KeyError, TypeError, zlib.error, OverflowError):
        return None


def records(root: Path, market, fingerprint=None):
    ticker = market["ticker"]
    if not TICKER.fullmatch(ticker):
        raise Unusable("Invalid market")
    day = parse_utc(market["open_time"]).date()
    base = root / "raw" / f"date={day}" / f"market={ticker}" / "orderbook_ws.jsonl"
    archive = base.with_suffix(".jsonl.gz")
    # Only completed collector archives. A mutable tape has no final extent.
    if not archive.is_file() or base.exists():
        raise Unusable("No sealed book")
    with gzip.open(archive, "rb") as stream:
        total = 0
        while line := stream.readline(4 * 1024 * 1024 + 1):
            total += len(line)
            if not line.endswith(b"\n") or total > 4 * 1024 ** 3:
                raise Unusable("Incomplete or oversized book")
            if fingerprint is not None:
                fingerprint.update(line)
            yield json.loads(line)


def pressure(root, home, now):
    if (home / "PAUSE").exists():
        return "Paused by operator"
    for path in ("quiet/results.json", "trials/report/results.json"):
        try:
            with (root / path).open("rb") as stream:
                state = json.loads(stream.read(2_000_000))
            stamp = parse_utc(state["as_of"])
            if not stamp or not -2 <= (now - stamp).total_seconds() <= 30:
                return "Waiting for practice readers"
        except (ValueError, TypeError, KeyError, OSError):
            return "Waiting for practice readers"
    return None
