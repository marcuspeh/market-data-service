from functools import lru_cache
from pathlib import Path
from datetime import date, datetime, timezone

try:
    from zoneinfo import ZoneInfo  # type: ignore[import-not-found]

    NY_TZ: ZoneInfo | None = ZoneInfo("America/New_York")
except ImportError:  # pragma: no cover — only on Python <3.9
    NY_TZ = None  # type: ignore[assignment]

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # Layout: <data_dir>/market/<TICKER>/<YEAR>.parquet
    #         <data_dir>/corporate_actions/<TICKER>.parquet
    #         <data_dir>/constituents/<TICKER>.parquet
    #         <data_dir>/market_intraday/<TICKER>/<INTERVAL>/<MONTH>.parquet
    data_dir: str = Field(default="./data")

    polygon_api_key: str = Field(default="")
    polygon_base_url: str = Field(default="https://api.polygon.io")

    # How many symbols of a batch are fetched at the same time. A batch is
    # a fan-out over Polygon/Longbridge, so it is bounded to keep the
    # upstream from seeing a burst of concurrent requests. Lower it on a
    # tier with a low request rate limit — Polygon's free tier allows
    # 5 requests per minute. The floor is 1: a batch semaphore of 0
    # would never release and the request would hang.
    max_concurrent_fetches: int = Field(default=32, ge=1, le=256)

    # Exchange calendar backing /market-calendar. "XNYS" is the US
    # equities calendar; exchange_calendars aliases NYSE / NASDAQ / XNAS
    # to it, so the three are interchangeable.
    market_calendar_name: str = Field(default="XNYS")

    # How many bars one intraday request may return. The bound is the
    # service's, not the upstream's: a window that cannot be served is
    # rejected before any upstream call is made.
    intraday_max_bars: int = Field(default=50_000, ge=1)

    # Host port for the FastAPI app when run via docker-compose.
    app_port: int = Field(default=3556)

    # Longbridge OpenAPI (API Key auth). Credentials from open.longbridge.com.
    longbridge_app_key: str = Field(default="")
    longbridge_app_secret: str = Field(default="")
    longbridge_access_token: str = Field(default="")
    longbridge_timeout_seconds: float = Field(default=10.0)
    # How often the background health probe checks the Longbridge session.
    # /health reports unhealthy when the last probe failed or is older
    # than three intervals.
    longbridge_probe_interval_seconds: float = Field(default=60.0, gt=0)
    longbridge_region_suffix: str = Field(default=".US")
    # OpenAPI endpoint region: "us" (default), "hk" or "cn". The SDK picks
    # by your location, which is wrong when the service runs on a host in
    # a different region — set this explicitly in that case.
    longbridge_region: str = Field(default="us")

    # Logging SDK (logging_system). The project name is used as the
    # Kafka message key, so the logging collector partitions all events
    # for this service together.
    log_kafka_brokers: str = Field(default="logging-kafka:9092")
    log_topic: str = Field(default="logs")
    log_project: str = Field(default="market-data")
    # 0 = synchronous sends; >0 buffers on a worker thread (drop-oldest).
    log_async_capacity: int = Field(default=4096)
    log_flush_interval: float = Field(default=1.0)
    # Set to a non-empty value (e.g. "0") to fully disable the SDK and
    # fall back to stderr-only logging. Useful for tests and CI.
    log_disabled: bool = Field(default=False)
    # Stdlib log level for the SDK's LoggingHandler.
    log_level: str = Field(default="INFO")

    @property
    def market_data_dir(self) -> Path:
        return Path(self.data_dir) / "market"

    @property
    def corporate_actions_dir(self) -> Path:
        return Path(self.data_dir) / "corporate_actions"

    @property
    def market_intraday_dir(self) -> Path:
        return Path(self.data_dir) / "market_intraday"

    @property
    def constituents_dir(self) -> Path:
        return Path(self.data_dir) / "constituents"

    @staticmethod
    def now_ny_date() -> date:
        """Today on the US/Eastern calendar — the date that owns the live bar."""
        return ny_now().date()


def ny_now() -> datetime:
    """Wall-clock time in US/Eastern."""
    if NY_TZ is None:  # pragma: no cover — only on Python <3.9
        return datetime.now(timezone.utc).replace(tzinfo=None)
    return datetime.now(NY_TZ)


def ny_from_ts(ts_ms: int) -> date:
    """ET calendar date for an epoch-ms timestamp."""
    if NY_TZ is None:  # pragma: no cover — only on Python <3.9
        return datetime.utcfromtimestamp(ts_ms / 1000).date()
    return datetime.fromtimestamp(ts_ms / 1000, tz=NY_TZ).date()


def ny_midnight_ts(d: date) -> int:
    """Epoch-ms for NY-midnight on ``d``."""
    if NY_TZ is None:  # pragma: no cover — only on Python <3.9
        return int(
            datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
            * 1000
        )
    return int(
        datetime(d.year, d.month, d.day, tzinfo=NY_TZ)
        .astimezone(timezone.utc)
        .timestamp()
        * 1000
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()