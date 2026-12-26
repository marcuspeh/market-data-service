"""HTTP-level tests for the GET /market-data/{ticker} endpoint.

Both services are replaced by stubs, so no upstream (Polygon / Longbridge)
is contacted — these tests cover the endpoint's contract only: which
service an interval routes to, and how failures are mapped to a status.
"""
from __future__ import annotations

from datetime import date

import httpx
import pytest
from fastapi import FastAPI

from app.api.market_data import router
from app.api.schemas import build_bars_response
from app.clients.polygon import PolygonError
from app.services.intervals import Interval


def _bars_payload(ticker: str, start: date, end: date, **extra) -> dict:
    return {
        "ticker": ticker,
        "from": start,
        "to": end,
        "backfilled_bars": 0,
        "bars": [
            {
                "ticker": ticker,
                "timestamp": 1762992000000,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1000.0,
                "vwap": None,
                "trade_count": None,
                "source": "cache",
            }
        ],
        **extra,
    }


class FakeDailyService:
    """Records the daily calls and replays a canned payload."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def get_bars(
        self, ticker: str, start: date, end: date, *, adjusted: bool = True
    ) -> dict:
        self.calls.append(
            {
                "ticker": ticker,
                "start": start,
                "end": end,
                "adjusted": adjusted,
            }
        )
        return _bars_payload(ticker, start, end)


class FakeIntradayService:
    """Records the intraday calls and replays a canned payload."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.error: Exception | None = None

    async def get_bars(
        self,
        ticker: str,
        start: date,
        end: date,
        interval: Interval,
        *,
        adjusted: bool = True,
    ) -> dict:
        self.calls.append(
            {
                "ticker": ticker,
                "start": start,
                "end": end,
                "interval": interval,
                "adjusted": adjusted,
            }
        )
        if self.error is not None:
            raise self.error
        return _bars_payload(ticker, start, end, interval=str(interval))


@pytest.fixture
def daily_service(app: FastAPI) -> FakeDailyService:
    fake = FakeDailyService()
    app.state.market_data_service = fake
    return fake


@pytest.fixture
def intraday_service(app: FastAPI) -> FakeIntradayService:
    fake = FakeIntradayService()
    app.state.intraday_bars_service = fake
    return fake


@pytest.fixture
def app() -> FastAPI:
    """A bare app exposing only the market-data router."""
    application = FastAPI()
    application.include_router(router)
    return application


@pytest.fixture
async def client(app: FastAPI):
    """An HTTP client bound to the app in-process."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as http_client:
        yield http_client


async def test_default_interval_uses_the_daily_service(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL", params={"from": "2026-11-01", "to": "2026-11-13"}
    )

    assert response.status_code == 200
    assert len(daily_service.calls) == 1
    assert intraday_service.calls == []
    call = daily_service.calls[0]
    assert call["ticker"] == "AAPL"
    assert call["start"] == date(2026, 11, 1)
    assert call["end"] == date(2026, 11, 13)
    assert call["adjusted"] is True


async def test_intraday_interval_uses_the_intraday_service(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
        },
    )

    assert response.status_code == 200
    assert daily_service.calls == []
    assert len(intraday_service.calls) == 1
    call = intraday_service.calls[0]
    assert call["ticker"] == "AAPL"
    assert call["start"] == date(2026, 11, 1)
    assert call["end"] == date(2026, 11, 13)
    assert call["interval"] is Interval.MIN_5
    assert call["adjusted"] is True


async def test_unadjusted_uses_the_daily_service(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "adjusted": "false",
        },
    )

    assert response.status_code == 200
    assert len(daily_service.calls) == 1
    assert daily_service.calls[0]["adjusted"] is False
    assert intraday_service.calls == []


async def test_unadjusted_intraday_uses_the_intraday_service(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
            "adjusted": "false",
        },
    )

    assert response.status_code == 200
    assert daily_service.calls == []
    assert len(intraday_service.calls) == 1
    assert intraday_service.calls[0]["adjusted"] is False


async def test_traversal_ticker_is_rejected_before_any_service_call(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/%2E%2E",
        params={"from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 400
    assert "invalid ticker symbol" in response.json()["detail"]
    assert daily_service.calls == []
    assert intraday_service.calls == []


async def test_dotted_traversal_ticker_is_rejected(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
):
    response = await client.get(
        "/market-data/AAPL..",
        params={"from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 400
    assert daily_service.calls == []


async def test_non_boolean_adjusted_is_rejected(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL",
        params={"from": "2026-11-01", "to": "2026-11-13", "adjusted": "maybe"},
    )

    assert response.status_code == 422
    assert daily_service.calls == []
    assert intraday_service.calls == []


async def test_unknown_interval_is_rejected(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "2h",
        },
    )

    assert response.status_code == 422
    assert daily_service.calls == []
    assert intraday_service.calls == []


async def test_over_cap_window_is_a_bad_request(
    client: httpx.AsyncClient, intraday_service: FakeIntradayService
):
    intraday_service.error = ValueError("a 5m window of 60000 bars is over the limit")

    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
        },
    )

    assert response.status_code == 400
    assert "over the limit" in response.json()["detail"]


async def test_upstream_error_is_a_bad_gateway(
    client: httpx.AsyncClient, intraday_service: FakeIntradayService
):
    intraday_service.error = PolygonError("Polygon HTTP 403 for AAPL")

    response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
        },
    )

    assert response.status_code == 502
    assert "Polygon HTTP 403" in response.json()["detail"]


async def test_response_carries_the_interval(
    client: httpx.AsyncClient,
    daily_service: FakeDailyService,
    intraday_service: FakeIntradayService,
):
    daily_response = await client.get(
        "/market-data/AAPL", params={"from": "2026-11-01", "to": "2026-11-13"}
    )
    intraday_response = await client.get(
        "/market-data/AAPL",
        params={
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
        },
    )

    assert daily_response.json()["interval"] == "1d"
    assert intraday_response.json()["interval"] == "5m"


def test_payload_without_an_interval_decodes_as_daily():
    payload = _bars_payload("AAPL", date(2026, 11, 1), date(2026, 11, 13))

    assert build_bars_response(payload).interval == "1d"
