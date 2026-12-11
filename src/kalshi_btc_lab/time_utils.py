"""Timezone and UTC timestamp formatting helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc


class _PacificFallbackTz(tzinfo):
    """Pure-stdlib US Pacific (PST/PDT) fallback when Windows lacks the tzdata package."""

    def _is_dst(self, dt: datetime) -> bool:
        naive = dt.replace(tzinfo=None)
        mar1 = datetime(naive.year, 3, 1)
        mar_sun1 = mar1 + timedelta(days=(6 - mar1.weekday()) % 7)
        dst_start_local = mar_sun1 + timedelta(days=7, hours=2)

        nov1 = datetime(naive.year, 11, 1)
        nov_sun1 = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
        dst_end_local = nov_sun1 + timedelta(hours=2)
        return dst_start_local <= naive < dst_end_local

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(hours=-8)
        return timedelta(hours=-7 if self._is_dst(dt) else -8)

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt: datetime | None) -> str:
        if dt is None:
            return "PST"
        return "PDT" if self._is_dst(dt) else "PST"


_FALLBACK_ZONES: dict[str, tzinfo] = {
    "UTC": UTC,
    "America/Los_Angeles": _PacificFallbackTz(),
}


def resolve_timezone(tz_name: str) -> tzinfo:
    """Resolve an IANA timezone name, falling back cleanly for UTC/Los_Angeles if tzdata is absent."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        if tz_name in _FALLBACK_ZONES:
            return _FALLBACK_ZONES[tz_name]
        raise ValueError(f"Invalid DISPLAY_TIMEZONE: {tz_name!r}") from exc


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def utc_iso(dt: datetime | None = None) -> str:
    """Format a datetime as an ISO-8601 UTC string with microsecond precision and Z suffix."""
    target = dt.astimezone(UTC) if dt is not None else utc_now()
    return target.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_utc(value: str | int | float | None) -> datetime | None:
    """Parse an ISO-8601 string or epoch seconds/milliseconds into a UTC datetime."""
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
            if not math.isfinite(seconds):
                return None
            if abs(seconds) > 1e11:
                seconds /= 1000.0
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (OverflowError, OSError):
        return None
    except ValueError:
        try:
            seconds = float(text)
            if not math.isfinite(seconds):
                return None
            if abs(seconds) > 1e11:
                seconds /= 1000.0
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None


def format_local(value: str | datetime | None, tz_name: str = "America/Los_Angeles") -> str | None:
    """Format a UTC datetime or ISO string in the configured display timezone."""
    dt = parse_utc(value) if isinstance(value, str) else value
    if dt is None:
        return None
    return dt.astimezone(resolve_timezone(tz_name)).isoformat(timespec="seconds")
