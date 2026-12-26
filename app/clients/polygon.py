import asyncio
import math
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.config.settings import Settings
from app.logging_setup import client
from app.services.intervals import Interval

log = client()

#: HTTP statuses that are worth retrying: rate limiting and upstream
#: transient failures. Client errors (401/403/404, ...) fail immediately.
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
#: Retries after the first attempt.
MAX_RETRIES = 3
#: First backoff delay; doubles on each subsequent retry.
BACKOFF_BASE_SECONDS = 0.5
#: Upper bound on any single wait, including a server ``Retry-After``.
MAX_RETRY_DELAY_SECONDS = 60.0


class PolygonError(RuntimeError):
    pass


class PolygonClient:
    """Thin async wrapper over Polygon's reference + aggregate endpoints.

    Daily bars are always requested **raw** (``adjusted=false``): the
    parquet cache stores vendor prices verbatim and the adjusted view is
    rebuilt on read from the split/dividend records fetched here. That
    keeps stored numbers stable and makes reconciliations deterministic.
    """

    def __init__(self, settings: Settings, *, timeout: float = 15.0) -> None:
        self._settings = settings
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        """The shared HTTP client for this client instance.

        One client is reused for every request. ``httpx.AsyncClient``
        builds a fresh TLS context on construction (~15ms, re-reading the
        CA bundle from disk) and its own connection pool, so creating one
        per call makes a large batch pay that cost — plus a TCP and TLS
        handshake — for every upstream request it makes.
        """
        if self._client is None:
            concurrency = self._settings.max_concurrent_fetches
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                limits=httpx.Limits(
                    max_connections=concurrency + 4,
                    max_keepalive_connections=concurrency,
                ),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the shared HTTP client and its connection pool."""
        client = self._client
        # Dropped before the close: a caller arriving mid-close would
        # otherwise be handed the very client being closed.
        self._client = None
        if client is not None:
            await client.aclose()

    async def fetch_daily_bars(
        self,
        ticker: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        """Fetch unadjusted (raw) daily bars; today's bar comes from Longbridge."""
        url = (
            f"{self._settings.polygon_base_url}/v2/aggs/ticker/{ticker}/range"
            f"/1/day/{start.isoformat()}/{end.isoformat()}"
        )
        params: dict[str, Any] = {
            "adjusted": "false",
            "sort": "asc",
            "limit": 5000,
        }
        return await self._fetch_all(url, params, ticker)

    async def fetch_intraday_bars(
        self,
        ticker: str,
        interval: Interval,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        """Fetch unadjusted (raw) intraday aggregate bars for a span.

        The 50,000-bar page is the largest Polygon allows and a full one
        is roughly 10 MB, so the request needs a timeout far longer than
        the 15 s the daily path uses.  Prices are raw for the same reason
        the daily path's are: the cache stores vendor prices verbatim and
        the adjusted view is rebuilt on read.
        """
        url = (
            f"{self._settings.polygon_base_url}/v2/aggs/ticker/{ticker}/range"
            f"/{interval.polygon_multiplier}/{interval.polygon_timespan}"
            f"/{start.isoformat()}/{end.isoformat()}"
        )
        params: dict[str, Any] = {
            "adjusted": "false",
            "sort": "asc",
            "limit": 50000,
        }
        return await self._fetch_all(url, params, ticker, timeout=60.0)

    async def fetch_splits(
        self,
        ticker: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        """Split records with ``start <= execution_date <= end``."""
        params: dict[str, Any] = {
            "ticker": ticker.upper(),
            "execution_date.gte": start.isoformat(),
            "execution_date.lte": end.isoformat(),
            "sort": "execution_date",
            "order": "asc",
            "limit": 1000,
        }
        return await self._fetch_all(
            f"{self._settings.polygon_base_url}/stocks/v1/splits", params, ticker
        )

    async def fetch_dividends(
        self,
        ticker: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        """Dividend records with ``start <= ex_dividend_date <= end``."""
        params: dict[str, Any] = {
            "ticker": ticker.upper(),
            "ex_dividend_date.gte": start.isoformat(),
            "ex_dividend_date.lte": end.isoformat(),
            "sort": "ex_dividend_date",
            "order": "asc",
            "limit": 1000,
        }
        return await self._fetch_all(
            f"{self._settings.polygon_base_url}/stocks/v1/dividends", params, ticker
        )

    async def _fetch_all(
        self,
        url: str,
        params: dict[str, Any] | None,
        ticker: str,
        *,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Page through a Polygon endpoint, concatenating ``results``.

        ``timeout`` overrides the client's default for this request only.
        It is left out of the call entirely when unset, so the daily path
        keeps using the shared client's timeout unchanged.
        """
        if not self._settings.polygon_api_key:
            raise PolygonError("POLYGON_API_KEY is not configured")

        headers = {"Authorization": f"Bearer {self._settings.polygon_api_key}"}
        results: list[dict[str, Any]] = []
        # Guards against a server that keeps handing back the same cursor.
        seen_urls: set[str] = set()

        client = self._http()
        while url:
            if url in seen_urls:
                raise PolygonError(
                    f"Polygon pagination loop detected for {ticker}: "
                    f"{url} was already fetched"
                )
            seen_urls.add(url)

            log.info("Polygon GET %s", url)
            # Built conditionally: passing ``timeout=None`` explicitly is
            # not the same as not passing it, and the daily path must keep
            # the client's own timeout.
            kwargs: dict[str, Any] = {"params": params, "headers": headers}
            if timeout is not None:
                kwargs["timeout"] = timeout
            attempt = 0
            while True:
                try:
                    resp = await client.get(url, **kwargs)
                except httpx.HTTPError as e:
                    raise PolygonError(
                        f"Polygon request for {ticker} failed: {e}"
                    ) from e
                if (
                    resp.status_code in RETRYABLE_STATUS_CODES
                    and attempt < MAX_RETRIES
                ):
                    delay = self._retry_delay(attempt, resp)
                    log.warn(
                        "Polygon HTTP %d for %s; retrying in %.1fs "
                        "(attempt %d/%d)",
                        resp.status_code,
                        ticker,
                        delay,
                        attempt + 1,
                        MAX_RETRIES,
                    )
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue
                try:
                    resp.raise_for_status()
                except httpx.HTTPStatusError as e:
                    raise PolygonError(
                        f"Polygon HTTP {e.response.status_code} for {ticker}: "
                        f"{e.response.text}"
                    ) from e
                break
            payload = resp.json()

            status = payload.get("status")
            if status not in ("OK", "DELAYED"):
                raise PolygonError(
                    f"Polygon returned status={status!r} for {ticker}: "
                    f"{payload.get('error') or payload.get('message')}"
                )

            results.extend(payload.get("results") or [])

            next_url = payload.get("next_url")
            if next_url:
                # The next page already carries its own query string
                # (including the ``cursor``), so params must not be
                # resent. ``params=None`` — not ``{}`` — because httpx
                # *replaces* the query string when given an empty dict,
                # which would drop the cursor and make Polygon serve
                # page 1 again forever.
                url = next_url
                params = None
            else:
                url = ""

        return results

    @staticmethod
    def _retry_delay(attempt: int, response: httpx.Response) -> float:
        """Seconds to wait before retrying ``response``.

        Honours ``Retry-After`` when present (seconds or HTTP-date) and
        falls back to exponential backoff otherwise. Every delay is
        capped so a bad header cannot stall the worker indefinitely.
        """
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            delay: float | None = None
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                except (TypeError, ValueError):
                    when = None
                if when is not None:
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    delay = max(
                        0.0,
                        (when - datetime.now(timezone.utc)).total_seconds(),
                    )
            if delay is not None and math.isfinite(delay):
                return min(max(delay, 0.0), MAX_RETRY_DELAY_SECONDS)
        return min(
            BACKOFF_BASE_SECONDS * (2 ** attempt),
            MAX_RETRY_DELAY_SECONDS,
        )
