"""Explain why closed Practice rounds failed the first screen.

The networkless research service runs this module. A small background reporter writes one
bounded summary beside the unchanged research worker, and the dashboard reads only that file.
It uses the same screen as the research service and never touches accounts or study results.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
import json
import logging
import math
import os
from pathlib import Path
import threading
from typing import Any
import zlib

from .lab_plan import PERIOD, atomic, boundary
from .time_utils import parse_utc, utc_iso, utc_now

LOG = logging.getLogger(__name__)

ROUNDS = 96
PAUSE_LIMIT_SECONDS = 5
PAUSE_LIMIT = timedelta(seconds=PAUSE_LIMIT_SECONDS)
# The readers finish a round's record shortly after it closes. Until then it has not failed.
SETTLE = timedelta(seconds=30)
AWAIT_READERS = timedelta(seconds=180)

REPORT_SECONDS = 60.0
RETRY_SECONDS = 15.0
STALE_SECONDS = 180
MAX_REPORT_BYTES = 100_000

READER_NAMES = ("quiet", "trials")
INPUTS = {
    "calendar": "state/kalshi_lab.sqlite3",
    "quiet": "quiet/observations.sqlite3",
    "trials": "trials/observations.sqlite3",
}
NO_MARKET = "Missing or ambiguous market"
ISSUES = {
    "missing": "missing",
    "partial": "partial",
    "no samples": "no_samples",
    "gap": "gap",
    "pause ≥5s": "pause",
}
CODES = {*ISSUES.values(), "invalid_pause"}
CAUSES = {"late_first_book", "other_pause", "one_reader", "other_unmeasured", "unknown"}
COUNTS = ("samples", "gaps", "delayed", "reconnects")
UNAVAILABLE: dict[str, Any] = {"state": "unavailable", "missing": []}


def _seconds(value: Any) -> float | None:
    """Cut to the millisecond, never up, so 4.9999 cannot read as 5."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        return float(Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_FLOOR))
    except ArithmeticError:
        return None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def first_book_delay(root: Path, item: dict[str, Any]) -> timedelta | None:
    """Time from the opening to the first saved book, exactly as recorded. Sealed archives only."""
    from .discovery.source import records

    try:
        saved = records(root, item["market"])
        try:
            received = parse_utc(next(saved)["received_at_utc"])
        finally:
            saved.close()
        opened = parse_utc(item["open"])
        return received - opened if received and opened else None
    except (StopIteration, OSError, EOFError, ValueError, KeyError, TypeError, zlib.error, OverflowError):
        return None


def describe(item: dict[str, Any], first_book: timedelta | None, readers: tuple[str, ...]) -> dict[str, Any]:
    """Turn one failed screen result into fixed codes and measured numbers."""
    opened = parse_utc(item["open"])
    if opened is None:
        raise ValueError("Round without an opening time")
    rows = []
    for name in readers:
        stats = item["stats"].get(name) or {}
        pause = _seconds(stats.get("pause"))
        issues = [code for text, code in ISSUES.items() if f"{name} {text}" in item["reasons"]]
        if "pause" in issues and (pause is None or pause < PAUSE_LIMIT_SECONDS):
            issues[issues.index("pause")] = "invalid_pause"
        rows.append(dict(reader=name, issues=issues, pause=pause, **{k: _count(stats.get(k)) for k in COUNTS}))
    # A reader without a full, valid record says nothing about whether prices paused.
    unmeasured = any(r["pause"] is None or {"missing", "no_samples", "partial", "invalid_pause"} & set(r["issues"])
                     for r in rows if "pause" not in r["issues"])
    if not any("pause" in r["issues"] for r in rows):
        cause = None
    elif not item["shared"]:
        cause = "other_unmeasured" if unmeasured else "one_reader"
    elif first_book is None:
        cause = "unknown"
    else:
        cause = "late_first_book" if first_book >= PAUSE_LIMIT else "other_pause"
    shown = _seconds(first_book.total_seconds()) if first_book is not None else None
    return dict(open=utc_iso(opened), close=utc_iso(opened + PERIOD), market=NO_MARKET not in item["reasons"],
                readers=rows, cause=cause, first_book=shown if cause in ("late_first_book", "other_pause") else None)


class FeedQuality:
    """Build the summary. A saved first-book time is read once per round."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._first: dict[str, timedelta] = {}

    def missing(self) -> list[str]:
        found = []
        for name, path in INPUTS.items():
            try:
                if not (self.root / path).is_file():
                    found.append(name)
            except OSError:
                found.append(name)
        return found

    def report(self, now: datetime) -> dict[str, Any]:
        # Imported on demand. The screen needs modules that exist only where the readers run.
        from .discovery.source import READERS, screen

        end = boundary(now)
        sample = screen(self.root, end - (ROUNDS + 1) * PERIOD, ROUNDS + 1)
        since = now - end
        awaiting = since < SETTLE or (since < AWAIT_READERS and len(sample[-1]["stats"]) < len(READERS))
        if awaiting:
            end -= PERIOD
        sample = sample[:-1] if awaiting else sample[1:]
        first: dict[str, timedelta] = {}
        rounds = []
        for item in reversed(sample):
            if not item["reasons"]:
                continue
            delay = None
            if item["shared"]:
                delay = self._first.get(item["open"])
                if delay is None:
                    delay = first_book_delay(self.root, item)
                if delay is not None:
                    first[item["open"]] = delay
            rounds.append(describe(item, delay, READERS))
        self._first = first
        return dict(state="ready", missing=[], awaiting=awaiting, at=utc_iso(now), start=utc_iso(end - ROUNDS * PERIOD),
                    end=utc_iso(end), count=len(sample), clean=len(sample) - len(rounds), failed=len(rounds),
                    limit=PAUSE_LIMIT_SECONDS, rounds=rounds)


# --- Writing it, beside the research worker ---

class Reporter:
    """Publish the summary. A failure keeps the last good file, whose age then shows it is old."""

    def __init__(self, root: Path, path: Path) -> None:
        self.quality, self.path = FeedQuality(root), path

    def step(self) -> float:
        """Try once and return the wait before the next try."""
        try:
            if not self.path.parent.is_dir():
                return 2.0  # The worker creates this folder when it starts.
            now = utc_now()
            try:
                report = self.quality.report(now)
            except Exception as exc:
                self._log(exc)
                if read_report(self.path)["state"] != "ready":
                    atomic(self.path, dict(state="unavailable", at=utc_iso(now), missing=self.quality.missing()))
                return RETRY_SECONDS
            atomic(self.path, report)
            return RETRY_SECONDS if report["awaiting"] else REPORT_SECONDS
        except Exception as exc:
            self._log(exc)
            return RETRY_SECONDS

    @staticmethod
    def _log(exc: Exception) -> None:
        # Never emit data or paths.
        LOG.warning("Round summary not updated (%s). Retrying.", type(exc).__name__)

    def run(self, stop: threading.Event) -> None:
        if hasattr(os, "nice"):
            os.nice(15)
        while not stop.wait(self.step()):
            pass


# --- Reading it, in the dashboard ---

def _when(value: Any) -> str:
    parsed = parse_utc(value) if isinstance(value, str) else None
    if parsed is None:
        raise ValueError("Invalid time")
    return utc_iso(parsed)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Invalid number")
    return value


def _total(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= ROUNDS:
        raise ValueError("Invalid total")
    return value


def _reader(row: dict[str, Any]) -> dict[str, Any]:
    if row["reader"] not in READER_NAMES or not set(row["issues"]) <= CODES:
        raise ValueError("Invalid reader")
    return dict(reader=row["reader"], issues=list(row["issues"]), pause=_number(row["pause"]),
                **{k: _count(row[k]) for k in COUNTS})


def _round(row: dict[str, Any]) -> dict[str, Any]:
    cause, first_book = row["cause"], _number(row["first_book"])
    if cause is not None and cause not in CAUSES:
        raise ValueError("Invalid cause")
    # Only these two causes rest on a measured first book, and each means one side of the limit.
    measured = cause in ("late_first_book", "other_pause")
    if measured != (first_book is not None) or (
        first_book is not None and (first_book >= PAUSE_LIMIT_SECONDS) != (cause == "late_first_book")
    ):
        raise ValueError("Cause and first book disagree")
    if len(row["readers"]) != len(READER_NAMES) or {r["reader"] for r in row["readers"]} != set(READER_NAMES):
        raise ValueError("Expected each reader once")
    return dict(open=_when(row["open"]), close=_when(row["close"]), market=row["market"] is True,
                readers=[_reader(r) for r in row["readers"]], cause=cause, first_book=first_book)


def read_report(path: Path, now: datetime | None = None) -> dict[str, Any]:
    """Read one bounded summary and pass on only known fields. Anything else is simply unavailable."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            raise ValueError("Oversized report")
        data = json.loads(raw)
        if data["state"] != "ready":
            return dict(state="unavailable", missing=[k for k in INPUTS if k in data["missing"]])
        at = _when(data["at"])
        age = ((now or utc_now()) - parse_utc(at)).total_seconds()
        if len(data["rounds"]) > ROUNDS or data["limit"] != PAUSE_LIMIT_SECONDS:
            raise ValueError("Unexpected report")
        count, clean, failed = (_total(data[k]) for k in ("count", "clean", "failed"))
        rounds = [_round(r) for r in data["rounds"]]
        # Totals that do not match the failed rounds listed could show a failure as clean.
        if count != ROUNDS or clean + failed != count or not failed == len(rounds) == len({r["open"] for r in rounds}):
            raise ValueError("Totals and rounds disagree")
        return dict(state="ready", at=at, age=max(0, int(age)), stale=not -10 <= age <= STALE_SECONDS, missing=[],
                    awaiting=data["awaiting"] is True, start=_when(data["start"]), end=_when(data["end"]),
                    count=count, clean=clean, failed=failed, limit=PAUSE_LIMIT_SECONDS, rounds=rounds)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return dict(UNAVAILABLE)


def main(home: Path = Path("/research"), root: Path = Path("/input")) -> None:
    from .discovery import worker

    reporter = Reporter(root, home / "report" / "rounds.json")
    stop = threading.Event()
    threading.Thread(target=reporter.run, args=(stop,), name="round-summary", daemon=True).start()
    try:
        worker.run(home, root)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
