"""Async wrapper over the Longbridge OpenAPI QuoteContext for today's daily bar."""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable, Hashable
from datetime import date, datetime, timezone
from typing import Any

from longbridge.openapi import (  # type: ignore[import-not-found]
    AdjustType,
    Config,
    Period,
    QuoteContext,
    TradeSessions,
)

from app.config.settings import NY_TZ, Settings, ny_from_ts, ny_now
from app.logging_setup import client
from app.services.intervals import Interval

log = client()

DEFAULT_CACHE_TTL_SECONDS = 30.0  # 30 seconds

# Longbridge's ``Period`` for each intraday interval. The map lives here
# rather than in ``app.services.intervals`` so each vendor's mapping stays
# in that vendor's client.
PERIODS: dict[Interval, Period] = {
    Interval.MIN_1: Period.Min_1,
    Interval.MIN_5: Period.Min_5,
    Interval.MIN_15: Period.Min_15,
    Interval.MIN_30: Period.Min_30,
}


class LongbridgeError(RuntimeError):
    pass


class LongbridgeClient:
    """Async client for Longbridge daily history bars with a 5-minute in-process TTL."""

    def __init__(
        self,
        settings: Settings,
        *,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    ) -> None:
        self._settings = settings
        self._cache_ttl_seconds = cache_ttl_seconds

        self._cache: dict[tuple[Any, ...], tuple[Any, float]] = {}
        self._inflight: dict[tuple[Any, ...], asyncio.Future] = {}
        self._lock = threading.Lock()

        # Lazy so the service boots without LONGBRIDGE_* credentials.
        self._ctx: Any | None = None

    @property
    def credentials_configured(self) -> bool:
        s = self._settings
        return all(
            (credential or "").strip()
            for credential in (
                s.longbridge_app_key,
                s.longbridge_app_secret,
                s.longbridge_access_token,
            )
        )

    def _ensure_ctx(self) -> Any:
        if self._ctx is None:
            self._ctx = QuoteContext(
                Config.from_apikey(
                    self._settings.longbridge_app_key,
                    self._settings.longbridge_app_secret,
                    self._settings.longbridge_access_token,
                    http_url=self._http_url(),
                )
            )
        return self._ctx

    def _http_url(self) -> str | None:
        """REST endpoint for the configured region.

        The SDK resolves its endpoint from the ``LONGBRIDGE_REGION``
        environment variable, but pydantic-settings loads ``.env`` into
        the settings object only — it never exports to ``os.environ``.
        The region is therefore translated to the endpoint URL here and
        passed explicitly, so ``.env`` actually takes effect.

        ``cn`` selects the mainland-China endpoints; everything else
        uses the global endpoints.
        """
        region = (self._settings.longbridge_region or "").strip().lower()
        if region == "cn":
            return "https://openapi.longbridge.cn"
        return None

    async def _cached(
        self,
        key: Hashable,
        fetch: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Return the cached value for ``key``, calling ``fetch`` on a miss.

        Concurrent callers with the same key share one in-flight future, so a
        burst of requests for the same ticker makes a single upstream call.
        """
        now = time.monotonic()

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[1] > now:
                log.debug("Longbridge cache hit for %s", key)
                return cached[0]
            self._cache.pop(key, None)

        loop = asyncio.get_running_loop()
        with self._lock:
            inflight = self._inflight.get(key)
            if inflight is not None:
                is_owner = False
                future = inflight
            else:
                future = loop.create_future()
                self._inflight[key] = future
                is_owner = True

        if not is_owner:
            return await future

        try:
            value = await fetch()
        except BaseException as e:
            with self._lock:
                self._inflight.pop(key, None)
                if not future.done():
                    future.set_exception(e)
                    # Mark the exception retrieved: with no follower
                    # awaiting the future, asyncio would otherwise log
                    # "Future exception was never retrieved".
                    future.exception()
            raise
        else:
            stored_at = time.monotonic()
            with self._lock:
                expired = [
                    cached_key
                    for cached_key, (_, expires_at) in self._cache.items()
                    if expires_at <= stored_at
                ]
                for cached_key in expired:
                    self._cache.pop(cached_key, None)
                self._cache[key] = (
                    value,
                    stored_at + self._cache_ttl_seconds,
                )
                self._inflight.pop(key, None)
                if not future.done():
                    future.set_result(value)
            return value

    async def aclose(self) -> None:
        """Drop the QuoteContext so its session can be released."""
        self._ctx = None

    async def probe(self) -> None:
        """Make a minimal authenticated call to verify the session is healthy.

        Used by the background health probe: any success proves the
        credentials and endpoint work; errors raise :class:`LongbridgeError`.
        """
        if not self.credentials_configured:
            raise LongbridgeError("Longbridge credentials are not configured")
        symbol = self._format_symbol("AAPL")
        timeout = self._settings.longbridge_timeout_seconds

        def _call() -> list[Any]:
            return self._ensure_ctx().candlesticks(
                symbol,
                Period.Day,
                1,
                AdjustType.NoAdjust,
            )

        try:
            await asyncio.wait_for(asyncio.to_thread(_call), timeout=timeout)
        except asyncio.TimeoutError as e:
            raise LongbridgeError(
                f"Longbridge probe timed out after {timeout}s"
            ) from e
        except Exception as e:
            raise LongbridgeError(f"Longbridge probe failed: {e}") from e

    async def fetch_today_bar(self, ticker: str) -> dict[str, Any] | None:
        """Fetch today's single daily bar for ``ticker``; returns None if none yet."""
        key = (ticker.upper(), self._today_ny())
        return await self._cached(key, lambda: self._fetch_today_bar_uncached(ticker))

    async def fetch_session_bars(
        self,
        ticker: str,
        interval: Interval,
        count: int,
    ) -> list[dict[str, Any]]:
        """Fetch today's intraday candles for ``ticker`` at ``interval``.

        The candles come back in the Polygon raw shape so the daily and the
        intraday upstreams can be handled identically.  ``count`` is capped at
        the 1000 candles Longbridge returns per request.
        """
        # The response is limited to ``count`` candles, so a cached list
        # from a smaller request must not satisfy a larger one.
        key = (ticker.upper(), interval, self._today_ny(), min(count, 1000))
        return await self._cached(
            key,
            lambda: self._fetch_session_bars_uncached(ticker, interval, count),
        )

    async def _fetch_session_bars_uncached(
        self,
        ticker: str,
        interval: Interval,
        count: int,
    ) -> list[dict[str, Any]]:
        """Pull today's intraday candles on a worker thread."""
        symbol = self._format_symbol(ticker)
        timeout = self._settings.longbridge_timeout_seconds
        # Longbridge caps how many candles one call returns.
        requested = min(count, 1000)

        def _call() -> list[Any]:
            return self._ensure_ctx().candlesticks(
                symbol,
                PERIODS[interval],
                requested,
                AdjustType.NoAdjust,
                TradeSessions.Intraday,
            )

        try:
            candles = await asyncio.wait_for(
                asyncio.to_thread(_call), timeout=timeout
            )
        except asyncio.TimeoutError as e:
            raise LongbridgeError(
                f"Longbridge request for {ticker} timed out after {timeout}s"
            ) from e
        except Exception as e:
            raise LongbridgeError(f"Longbridge request for {ticker} failed: {e}") from e

        return [
            {
                "t": self._intraday_candle_ms(candle),
                "o": float(candle.open),
                "h": float(candle.high),
                "l": float(candle.low),
                "c": float(candle.close),
                "v": float(candle.volume or 0),
                "vw": None,  # Longbridge intraday bars don't expose VWAP
                "n": None,  # Longbridge intraday bars don't expose trade count
            }
            for candle in candles
        ]

    async def _fetch_today_bar_uncached(self, ticker: str) -> dict[str, Any] | None:
        """Pull the most recent daily candle on a worker thread."""
        symbol = self._format_symbol(ticker)
        timeout = self._settings.longbridge_timeout_seconds

        def _call() -> list[Any]:
            return self._ensure_ctx().candlesticks(
                symbol,
                Period.Day,
                2,
                AdjustType.NoAdjust,
            )

        try:
            candles = await asyncio.wait_for(
                asyncio.to_thread(_call), timeout=timeout
            )
        except asyncio.TimeoutError as e:
            raise LongbridgeError(
                f"Longbridge request for {ticker} timed out after {timeout}s"
            ) from e
        except Exception as e:
            raise LongbridgeError(f"Longbridge request for {ticker} failed: {e}") from e

        if not candles:
            return None
        last = candles[-1]
        ts_ms = self._candle_ts_ms(last)

        bar_date = ny_from_ts(ts_ms)
        today = self._today_ny()
        if bar_date != today:
            # Before the open — and on weekends/holidays — the most recent
            # completed daily candle belongs to an earlier session. That
            # bar is already in the local cache, so reporting it here
            # would duplicate the date and leave today's session missing.
            log.info(
                "Longbridge's latest daily bar for %s is %s, not %s; "
                "no bar for the current session yet",
                ticker, bar_date, today,
            )
            return None

        return {
            "t": ts_ms,
            "o": float(last.open),
            "h": float(last.high),
            "l": float(last.low),
            "c": float(last.close),
            "v": float(last.volume or 0),
            "vw": None,  # Longbridge daily bars don't expose per-share VWAP
            "n": None,  # Longbridge daily bars don't expose trade count
        }

    def _format_symbol(self, ticker: str) -> str:
        """Map a US ticker to Longbridge's ``<TICKER>.<REGION>`` form.

        Three cases:

        * Bare US ticker (no dot) → append the configured US region suffix
          (e.g. ``AAPL`` → ``AAPL.US``).
        * US OCC class-share ticker like ``BRK.B`` / ``BRK.A`` / ``BF.B``
          where the trailing segment is a single letter → the dot is part of
          the OCC symbol, not a region; append ``.US`` (e.g. ``BRK.B.US``).
        * Anything else with a dot is assumed to already carry a non-US
          region suffix (e.g. ``700.HK``) and is passed through unchanged.
        """
        upper = ticker.upper()
        region_suffix = self._settings.longbridge_region_suffix.lstrip(".").upper()
        if "." in upper:
            tail = upper.rsplit(".", 1)[-1]
            if tail == region_suffix:
                return upper
            if len(tail) != 1 or not tail.isalpha():
                return upper
        return f"{upper}{self._settings.longbridge_region_suffix}"

    @staticmethod
    def _candle_ts_ms(candle: Any) -> int:
        """Return NY-midnight epoch-ms for ``candle.timestamp``.

        The SDK hands back a **naive** datetime whose wall-clock fields are
        the *session date* in US/Eastern — not a UTC instant. Reading it as
        UTC would shift the bar back a day (00:00 ET is 05:00 UTC, so
        ``2026-11-05 00:00`` would land on ``2026-11-04``), and the bar
        would then be filed under the wrong session.

        A naive timestamp is therefore anchored to ET directly. An
        aware one already carries a real instant, so it is converted.
        """
        ts = candle.timestamp
        if isinstance(ts, datetime):
            if ts.tzinfo is None:
                # Naive: the fields are already the ET session date.
                if NY_TZ is None:  # pragma: no cover - Python <3.9
                    ts = ts.replace(tzinfo=timezone.utc)
                else:
                    ts = ts.replace(tzinfo=NY_TZ)
            ts = ts.astimezone(timezone.utc)
        else:  # pragma: no cover - defensive for future SDK shapes
            ts = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        if NY_TZ is None:
            return int(ts.timestamp() * 1000)
        ny_date = ts.astimezone(NY_TZ).date()
        return int(
            datetime(ny_date.year, ny_date.month, ny_date.day, tzinfo=NY_TZ)
            .astimezone(timezone.utc)
            .timestamp()
            * 1000
        )

    @staticmethod
    def _intraday_candle_ms(candle: Any) -> int:
        """Return the epoch-ms of an intraday candle's real instant.

        A daily candle's timestamp is the session *date*, so ``_candle_ts_ms``
        collapses it to NY midnight.  An intraday candle's timestamp is a real
        clock time, so it must be kept as the instant it names: collapsing it
        would destroy the bar times.

        A naive timestamp holds US/Eastern wall-clock fields — the same
        convention ``_candle_ts_ms`` documents — so it is anchored to ET
        rather than read as UTC.
        """
        ts = candle.timestamp
        if isinstance(ts, datetime):
            if ts.tzinfo is None:
                # Naive: the fields are already the ET wall clock.
                if NY_TZ is None:  # pragma: no cover - Python <3.9
                    ts = ts.replace(tzinfo=timezone.utc)
                else:
                    ts = ts.replace(tzinfo=NY_TZ)
            ts = ts.astimezone(timezone.utc)
        else:  # pragma: no cover - defensive for future SDK shapes
            ts = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        return int(ts.timestamp() * 1000)

    @staticmethod
    def _today_ny() -> date:
        """Today on the Nasdaq (US/Eastern) trading calendar."""
        return ny_now().date()