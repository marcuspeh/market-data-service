"""Async + sync HTTP client for the market-data-service proxy."""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Optional
from urllib.parse import quote

import httpx

from .models import (
    Bar,
    BarsResponse,
    BatchBarsResponse,
    ConstituentSnapshot,
    ConstituentsRangeResponse,
    ConstituentsResponse,
    MarketCalendarResponse,
    Segment,
    SymbolError,
)


class MarketDataServiceError(Exception):
    """Base error for the SDK."""


class ConstituentsNotFoundError(MarketDataServiceError):
    """Raised when the proxy reports no snapshot for ``(symbol, date)``."""

    def __init__(self, symbol: str, snapshot_date: date) -> None:
        super().__init__(
            f"no constituents snapshot for {symbol} on {snapshot_date.isoformat()}"
        )
        self.symbol = symbol
        self.snapshot_date = snapshot_date


class ConstituentsRangeNotFoundError(MarketDataServiceError):
    """Raised when the proxy reports no snapshots in the requested range."""

    def __init__(self, symbol: str, from_: date, to: Optional[date]) -> None:
        end = to.isoformat() if to is not None else "today"
        super().__init__(
            f"no constituents snapshots for {symbol} between "
            f"{from_.isoformat()} and {end}"
        )
        self.symbol = symbol
        self.from_ = from_
        self.to = to


class UnsupportedSymbolError(MarketDataServiceError):
    """Raised when the proxy rejects the requested ETF symbol."""

    def __init__(self, symbol: str, detail: str) -> None:
        super().__init__(detail)
        self.symbol = symbol


_DEFAULT_BASE_URL = "http://localhost:3556"
_DEFAULT_TIMEOUT = 10.0


def _parse_date(value: str) -> date:
    # Server now emits RFC3339 timestamps like "2025-11-13T00:00:00Z";
    # ``date.fromisoformat`` accepts the bare date but not the time suffix,
    # so slice to the leading YYYY-MM-DD before parsing.
    return date.fromisoformat(value[:10])


def _parse_datetime(value: str | None) -> Optional[datetime]:
    """Parse an RFC3339 timestamp, tolerating a trailing ``Z``.

    ``datetime.fromisoformat`` only learned to read the ``Z`` suffix in
    Python 3.11, and this SDK supports 3.10 — so normalise it to an
    explicit offset first.
    """
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _build_market_calendar(payload: dict) -> MarketCalendarResponse:
    return MarketCalendarResponse(
        date=_parse_date(payload["date"]),
        status=str(payload["status"]),
        is_trading_day=bool(payload["is_trading_day"]),
        is_holiday=bool(payload["is_holiday"]),
        is_early_close=bool(payload["is_early_close"]),
        open=_parse_datetime(payload.get("open")),
        close=_parse_datetime(payload.get("close")),
    )


def _build_bar(payload: dict) -> Bar:
    return Bar(
        ticker=payload["ticker"],
        timestamp=int(payload["timestamp"]),
        open=float(payload["open"]),
        high=float(payload["high"]),
        low=float(payload["low"]),
        close=float(payload["close"]),
        volume=float(payload["volume"]),
        vwap=(float(payload["vwap"]) if payload.get("vwap") is not None else None),
        trade_count=(
            int(payload["trade_count"]) if payload.get("trade_count") is not None else None
        ),
        source=str(payload.get("source", "")),
    )


def _build_segment(payload: dict) -> Segment:
    return Segment(
        start=_parse_date(payload["start"]),
        end=_parse_date(payload["end"]),
        bars=int(payload.get("bars", 0)),
    )


def _build_constituents_range_response(
    payload: dict,
) -> ConstituentsRangeResponse:
    return ConstituentsRangeResponse(
        symbol=str(payload["symbol"]),
        from_=_parse_date(payload["from"]),
        to=_parse_date(payload["to"]),
        snapshots=[
            ConstituentSnapshot(
                date=_parse_date(s["date"]),
                constituents=list(s["constituents"]),
            )
            for s in payload.get("snapshots", [])
        ],
        source=str(payload.get("source", "")),
    )


def _build_bars_response(payload: dict) -> BarsResponse:
    served = payload.get("served_segment")
    return BarsResponse(
        ticker=str(payload["ticker"]),
        from_=_parse_date(payload["from"]),
        to=_parse_date(payload["to"]),
        backfilled_bars=int(payload.get("backfilled_bars", 0)),
        bars=[_build_bar(b) for b in payload.get("bars", [])],
        segments=[
            _build_segment(s) for s in payload.get("segments", [])
        ],
        served_segment=(
            _build_segment(served) if served is not None else None
        ),
        truncated=bool(payload.get("truncated", False)),
        interval=str(payload.get("interval", "1d")),
    )


def _build_batch_bars_response(payload: dict) -> BatchBarsResponse:
    return BatchBarsResponse(
        results=[_build_bars_response(r) for r in payload.get("results", [])],
        errors=[
            SymbolError(
                ticker=str(e["ticker"]),
                status_code=int(e["status_code"]),
                detail=str(e["detail"]),
            )
            for e in payload.get("errors", [])
        ],
    )


class _BaseClient:
    def __init__(
        self,
        base_url: str = _DEFAULT_BASE_URL,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def _raise_for_status(self, response: httpx.Response, url: str) -> None:
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = str(body.get("detail", ""))
            except Exception:
                detail = response.text
            raise MarketDataServiceError(
                f"market-data-service returned status {response.status_code} "
                f"for {url}: {detail or response.text}"
            )


class MarketDataClient(_BaseClient):
    """Async client for the market-data-service proxy."""

    def __init__(
        self,
        base_url: str = _DEFAULT_BASE_URL,
        timeout: float = _DEFAULT_TIMEOUT,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        super().__init__(base_url, timeout)
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout)

    async def __aenter__(self) -> "MarketDataClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def get_constituents(
        self, symbol: str, snapshot_date: date
    ) -> ConstituentsResponse:
        symbol = symbol.upper()
        url = f"{self._base_url}/constituents"
        params = {"etf": symbol, "date": snapshot_date.isoformat()}

        response = await self._http.get(url, params=params)

        if response.status_code == 404:
            raise ConstituentsNotFoundError(symbol, snapshot_date)
        if response.status_code == 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = str(body.get("detail", ""))
            except Exception:
                detail = response.text
            raise UnsupportedSymbolError(symbol, detail or "unsupported symbol")
        self._raise_for_status(response, url)

        payload = response.json()
        return ConstituentsResponse(
            symbol=str(payload["symbol"]),
            date=_parse_date(payload["date"]),
            constituents=list(payload["constituents"]),
            source=str(payload.get("source", "")),
        )

    async def get_constituents_range(
        self,
        symbol: str,
        from_: date,
        to: Optional[date] = None,
    ) -> ConstituentsRangeResponse:
        if to is not None and to < from_:
            raise ValueError("'to' must be on or after 'from'")
        symbol = symbol.upper()
        url = f"{self._base_url}/constituents"
        params = {"etf": symbol, "from": from_.isoformat()}
        if to is not None:
            params["to"] = to.isoformat()

        response = await self._http.get(url, params=params)

        if response.status_code == 404:
            raise ConstituentsRangeNotFoundError(symbol, from_, to)
        if response.status_code == 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = str(body.get("detail", ""))
            except Exception:
                detail = response.text
            raise UnsupportedSymbolError(symbol, detail or "unsupported symbol")
        self._raise_for_status(response, url)

        return _build_constituents_range_response(response.json())

    async def get_bars(
        self,
        ticker: str,
        from_: date,
        to: Optional[date] = None,
        *,
        interval: str = "1d",
        adjusted: bool = True,
    ) -> BarsResponse:
        """Return OHLCV bars for a ticker over a closed date range.

        ``interval`` selects the bar size ("1d", "1m", "5m", "15m",
        "30m"). The default is left out of the request, so the proxy
        keeps serving daily bars.

        ``adjusted`` defaults to True: prices are back-adjusted for
        splits and cash dividends. Pass ``adjusted=False`` for the raw,
        unadjusted series.
        """
        ticker = ticker.upper()
        params: dict[str, str] = {"from": from_.isoformat()}
        if to is not None:
            params["to"] = to.isoformat()
        if interval != "1d":
            params["interval"] = interval
        if not adjusted:
            params["adjusted"] = "false"

        url = f"{self._base_url}/market-data/{quote(ticker, safe='')}"
        response = await self._http.get(url, params=params)
        self._raise_for_status(response, url)

        return _build_bars_response(response.json())

    async def get_bars_batch(
        self,
        symbols: list[str],
        from_: date,
        to: Optional[date] = None,
        *,
        interval: str = "1d",
        adjusted: bool = True,
    ) -> BatchBarsResponse:
        """Return bars for several symbols in one request.

        The proxy fetches the symbols independently: one symbol failing
        upstream comes back in ``errors`` instead of failing the call.

        ``interval`` selects the bar size ("1d", "1m", "5m", "15m",
        "30m"). The default is left out of the request body.

        ``adjusted`` defaults to True: prices are back-adjusted for
        splits and cash dividends. Pass ``adjusted=False`` for the raw,
        unadjusted series.
        """
        body: dict[str, object] = {
            "symbols": [s.upper() for s in symbols],
            "from": from_.isoformat(),
        }
        if to is not None:
            body["to"] = to.isoformat()
        if interval != "1d":
            body["interval"] = interval
        if not adjusted:
            body["adjusted"] = False

        url = f"{self._base_url}/market-data/batch"
        response = await self._http.post(url, json=body)
        self._raise_for_status(response, url)
        return _build_batch_bars_response(response.json())

    async def get_market_calendar(self, market_date: date) -> MarketCalendarResponse:
        """Return the market session status for a single calendar date."""
        url = f"{self._base_url}/market-calendar"
        response = await self._http.get(url, params={"date": market_date.isoformat()})
        self._raise_for_status(response, url)
        return _build_market_calendar(response.json())


class SyncMarketDataClient(_BaseClient):
    """Synchronous wrapper around the async client."""

    def __init__(
        self,
        base_url: str = _DEFAULT_BASE_URL,
        timeout: float = _DEFAULT_TIMEOUT,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        super().__init__(base_url, timeout)
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout)
        self._loop = asyncio.new_event_loop()

    def __enter__(self) -> "SyncMarketDataClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        try:
            if self._owns_client:
                self._http.close()
        finally:
            self._loop.close()

    def get_constituents(
        self, symbol: str, snapshot_date: date
    ) -> ConstituentsResponse:
        symbol = symbol.upper()
        url = f"{self._base_url}/constituents"
        params = {"etf": symbol, "date": snapshot_date.isoformat()}

        response = self._http.get(url, params=params)

        if response.status_code == 404:
            raise ConstituentsNotFoundError(symbol, snapshot_date)
        if response.status_code == 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = str(body.get("detail", ""))
            except Exception:
                detail = response.text
            raise UnsupportedSymbolError(symbol, detail or "unsupported symbol")
        self._raise_for_status(response, url)

        payload = response.json()
        return ConstituentsResponse(
            symbol=str(payload["symbol"]),
            date=_parse_date(payload["date"]),
            constituents=list(payload["constituents"]),
            source=str(payload.get("source", "")),
        )

    def get_constituents_range(
        self,
        symbol: str,
        from_: date,
        to: Optional[date] = None,
    ) -> ConstituentsRangeResponse:
        if to is not None and to < from_:
            raise ValueError("'to' must be on or after 'from'")
        symbol = symbol.upper()
        url = f"{self._base_url}/constituents"
        params = {"etf": symbol, "from": from_.isoformat()}
        if to is not None:
            params["to"] = to.isoformat()

        response = self._http.get(url, params=params)

        if response.status_code == 404:
            raise ConstituentsRangeNotFoundError(symbol, from_, to)
        if response.status_code == 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    detail = str(body.get("detail", ""))
            except Exception:
                detail = response.text
            raise UnsupportedSymbolError(symbol, detail or "unsupported symbol")
        self._raise_for_status(response, url)

        return _build_constituents_range_response(response.json())

    def get_bars(
        self,
        ticker: str,
        from_: date,
        to: Optional[date] = None,
        *,
        interval: str = "1d",
        adjusted: bool = True,
    ) -> BarsResponse:
        """Return OHLCV bars for a ticker over a closed date range.

        ``interval`` selects the bar size ("1d", "1m", "5m", "15m",
        "30m"). The default is left out of the request, so the proxy
        keeps serving daily bars.

        ``adjusted`` defaults to True: prices are back-adjusted for
        splits and cash dividends. Pass ``adjusted=False`` for the raw,
        unadjusted series.
        """
        ticker = ticker.upper()
        params: dict[str, str] = {"from": from_.isoformat()}
        if to is not None:
            params["to"] = to.isoformat()
        if interval != "1d":
            params["interval"] = interval
        if not adjusted:
            params["adjusted"] = "false"

        url = f"{self._base_url}/market-data/{quote(ticker, safe='')}"
        response = self._http.get(url, params=params)
        self._raise_for_status(response, url)

        return _build_bars_response(response.json())

    def get_bars_batch(
        self,
        symbols: list[str],
        from_: date,
        to: Optional[date] = None,
        *,
        interval: str = "1d",
        adjusted: bool = True,
    ) -> BatchBarsResponse:
        """Return bars for several symbols in one request.

        The proxy fetches the symbols independently: one symbol failing
        upstream comes back in ``errors`` instead of failing the call.

        ``interval`` selects the bar size ("1d", "1m", "5m", "15m",
        "30m"). The default is left out of the request body.

        ``adjusted`` defaults to True: prices are back-adjusted for
        splits and cash dividends. Pass ``adjusted=False`` for the raw,
        unadjusted series.
        """
        body: dict[str, object] = {
            "symbols": [s.upper() for s in symbols],
            "from": from_.isoformat(),
        }
        if to is not None:
            body["to"] = to.isoformat()
        if interval != "1d":
            body["interval"] = interval
        if not adjusted:
            body["adjusted"] = False

        url = f"{self._base_url}/market-data/batch"
        response = self._http.post(url, json=body)
        self._raise_for_status(response, url)
        return _build_batch_bars_response(response.json())

    def get_market_calendar(self, market_date: date) -> MarketCalendarResponse:
        """Return the market session status for a single calendar date."""
        url = f"{self._base_url}/market-calendar"
        response = self._http.get(url, params={"date": market_date.isoformat()})
        self._raise_for_status(response, url)
        return _build_market_calendar(response.json())
