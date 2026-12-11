"""Configuration and hard safety invariants for the Kalshi KXBTC15M research lab."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
from urllib.parse import urlsplit

from .time_utils import resolve_timezone

ALLOWED_SERIES = "KXBTC15M"
ALLOWED_EXECUTION_MODE = "paper_readonly"
ALLOWED_HTTP_HOSTS = frozenset({"external-api.kalshi.com", "api.elections.kalshi.com"})
ALLOWED_WS_HOSTS = frozenset({"external-api-ws.kalshi.com", "api.elections.kalshi.com"})


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class LabConfig:
    """Immutable validated configuration for read-only collection and paper analytics."""

    execution_mode: str = ALLOWED_EXECUTION_MODE
    series_ticker: str = ALLOWED_SERIES
    display_timezone: str = "America/Los_Angeles"
    kalshi_api_base: str = "https://external-api.kalshi.com/trade-api/v2"
    kalshi_ws_url: str = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
    poll_interval_seconds: float = 2.0
    http_timeout_seconds: float = 8.0
    stale_after_seconds: float = 5.0
    orderbook_depth: int = 0
    settled_refresh_seconds: float = 60.0
    parquet_refresh_seconds: float = 300.0
    kalshi_api_key_id: str | None = None
    kalshi_private_key_path: Path | None = None
    ws_enable_brti: bool = True
    data_dir: Path = Path("var/data")
    research_dir: Path | None = Path("research/kalshi_research")
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    default_audit_contracts: Decimal = Decimal("100")
    balance_precision: Decimal = Decimal("0.0001")
    log_level: str = "INFO"

    # Dashboard & API authentication (fail-closed by default)
    auth_enabled: bool = True
    dashboard_username: str = "admin"
    dashboard_password_hash: str | None = None
    dashboard_session_secret: str | None = None
    cookie_secure: bool = True
    session_ttl_seconds: int = 43200
    trusted_proxy_count: int = 0
    trusted_proxy: str | None = None

    def __post_init__(self) -> None:
        if self.execution_mode != ALLOWED_EXECUTION_MODE:
            raise ValueError(
                f"Live order execution is not authorized; execution_mode must be {ALLOWED_EXECUTION_MODE!r}, "
                f"got {self.execution_mode!r}"
            )
        if self.series_ticker != ALLOWED_SERIES:
            raise ValueError(
                f"Scope is strictly restricted to {ALLOWED_SERIES!r}; got {self.series_ticker!r}"
            )
        resolve_timezone(self.display_timezone)

        api_parts = urlsplit(self.kalshi_api_base)
        if api_parts.scheme != "https" or api_parts.netloc not in ALLOWED_HTTP_HOSTS:
            raise ValueError(
                f"KALSHI_API_BASE must use https and one of {sorted(ALLOWED_HTTP_HOSTS)}; got {self.kalshi_api_base!r}"
            )

        ws_parts = urlsplit(self.kalshi_ws_url)
        if ws_parts.scheme != "wss" or ws_parts.netloc not in ALLOWED_WS_HOSTS:
            raise ValueError(
                f"KALSHI_WS_URL must use wss and one of {sorted(ALLOWED_WS_HOSTS)}; got {self.kalshi_ws_url!r}"
            )

        if not 0.5 <= self.poll_interval_seconds <= 60.0:
            raise ValueError("POLL_INTERVAL_SECONDS must be between 0.5 and 60.0")
        if not 0.2 <= self.http_timeout_seconds <= 30.0:
            raise ValueError("HTTP_TIMEOUT_SECONDS must be between 0.2 and 30.0")
        if not 0.5 <= self.stale_after_seconds <= 60.0:
            raise ValueError("STALE_AFTER_SECONDS must be between 0.5 and 60.0")
        if not 0 <= self.orderbook_depth <= 100:
            raise ValueError("ORDERBOOK_DEPTH must be between 0 and 100")
        if self.balance_precision not in (Decimal("0.0001"), Decimal("0.01")):
            raise ValueError("BALANCE_PRECISION must be 0.0001 or 0.01")

        if self.session_ttl_seconds < 60:
            raise ValueError("SESSION_TTL_SECONDS must be at least 60")
        if self.trusted_proxy_count < 0:
            raise ValueError("TRUSTED_PROXY_COUNT must be >= 0")

        if self.auth_enabled:
            if not self.dashboard_username.strip():
                raise ValueError("DASHBOARD_USERNAME must be non-empty when AUTH_ENABLED=true")
            if not self.dashboard_password_hash or "$" not in self.dashboard_password_hash:
                raise ValueError(
                    "DASHBOARD_PASSWORD_HASH (scrypt/werkzeug hash) is required when AUTH_ENABLED=true"
                )
            if not self.dashboard_session_secret or len(self.dashboard_session_secret) < 32:
                raise ValueError(
                    "DASHBOARD_SESSION_SECRET (at least 32 characters) is required when AUTH_ENABLED=true"
                )

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def parquet_dir(self) -> Path:
        return self.data_dir / "parquet"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "kalshi_lab.sqlite3"

    @property
    def credentials_configured(self) -> bool:
        return bool(
            self.kalshi_api_key_id
            and self.kalshi_private_key_path
            and self.kalshi_private_key_path.exists()
        )

    def ensure_directories(self) -> None:
        for path in (self.data_dir, self.raw_dir, self.state_dir, self.parquet_dir, self.logs_dir):
            path.mkdir(parents=True, exist_ok=True)

    def to_public_dict(self) -> dict:
        """Return non-sensitive config fields suitable for logs and API responses."""
        return {
            "execution_mode": self.execution_mode,
            "series_ticker": self.series_ticker,
            "display_timezone": self.display_timezone,
            "kalshi_api_base": self.kalshi_api_base,
            "kalshi_ws_url": self.kalshi_ws_url,
            "poll_interval_seconds": self.poll_interval_seconds,
            "http_timeout_seconds": self.http_timeout_seconds,
            "stale_after_seconds": self.stale_after_seconds,
            "orderbook_depth": self.orderbook_depth,
            "settled_refresh_seconds": self.settled_refresh_seconds,
            "parquet_refresh_seconds": self.parquet_refresh_seconds,
            "credentials_configured": self.credentials_configured,
            "ws_enable_brti": self.ws_enable_brti,
            "default_audit_contracts": format(self.default_audit_contracts, "f"),
            "balance_precision": format(self.balance_precision, "f"),
            "auth_enabled": self.auth_enabled,
            "cookie_secure": self.cookie_secure,
            "trusted_proxy_count": self.trusted_proxy_count,
            "trusted_proxy": self.trusted_proxy,
            "data_dir": str(self.data_dir),
            "research_dir": str(self.research_dir) if self.research_dir else None,
        }

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> LabConfig:
        source = env if env is not None else os.environ
        key_id = (source.get("KALSHI_API_KEY_ID") or "").strip() or None
        key_path_raw = (source.get("KALSHI_PRIVATE_KEY_PATH") or "").strip()
        key_path = Path(key_path_raw) if key_path_raw else None
        research_raw = (source.get("RESEARCH_DIR") or "").strip()
        if research_raw == "":
            default_research = Path("research/kalshi_research")
            research_dir = default_research if default_research.exists() else None
        else:
            research_dir = Path(research_raw)
        return cls(
            execution_mode=(source.get("EXECUTION_MODE") or ALLOWED_EXECUTION_MODE).strip(),
            series_ticker=(source.get("KALSHI_SERIES_TICKER") or ALLOWED_SERIES).strip(),
            display_timezone=(source.get("DISPLAY_TIMEZONE") or "America/Los_Angeles").strip(),
            kalshi_api_base=(source.get("KALSHI_API_BASE") or "https://external-api.kalshi.com/trade-api/v2").strip().rstrip("/"),
            kalshi_ws_url=(source.get("KALSHI_WS_URL") or "wss://external-api-ws.kalshi.com/trade-api/ws/v2").strip(),
            poll_interval_seconds=float(source.get("POLL_INTERVAL_SECONDS") or 2.0),
            http_timeout_seconds=float(source.get("HTTP_TIMEOUT_SECONDS") or 8.0),
            stale_after_seconds=float(source.get("STALE_AFTER_SECONDS") or 5.0),
            orderbook_depth=int(source.get("ORDERBOOK_DEPTH") or 0),
            settled_refresh_seconds=float(source.get("SETTLED_REFRESH_SECONDS") or 60.0),
            parquet_refresh_seconds=float(source.get("PARQUET_REFRESH_SECONDS") or 300.0),
            kalshi_api_key_id=key_id,
            kalshi_private_key_path=key_path,
            ws_enable_brti=_parse_bool(source.get("KALSHI_SUBSCRIPTIONS_ENABLE_BRTI"), True),
            data_dir=Path((source.get("DATA_DIR") or "var/data").strip()),
            research_dir=research_dir,
            http_host=(source.get("HTTP_HOST") or "127.0.0.1").strip(),
            http_port=int(source.get("HTTP_PORT") or 8000),
            default_audit_contracts=Decimal((source.get("DEFAULT_AUDIT_CONTRACTS") or "100").strip()),
            balance_precision=Decimal((source.get("BALANCE_PRECISION") or "0.0001").strip()),
            log_level=(source.get("LOG_LEVEL") or "INFO").strip().upper(),
            auth_enabled=_parse_bool(source.get("AUTH_ENABLED"), True),
            dashboard_username=(source.get("DASHBOARD_USERNAME") or "admin").strip(),
            dashboard_password_hash=(source.get("DASHBOARD_PASSWORD_HASH") or "").strip().strip("'\"") or None,
            dashboard_session_secret=(source.get("DASHBOARD_SESSION_SECRET") or "").strip() or None,
            cookie_secure=_parse_bool(source.get("COOKIE_SECURE"), True),
            session_ttl_seconds=int(source.get("SESSION_TTL_SECONDS") or 43200),
            trusted_proxy_count=int(source.get("TRUSTED_PROXY_COUNT") or 0),
            trusted_proxy=(source.get("TRUSTED_PROXY") or "").strip() or None,
        )
