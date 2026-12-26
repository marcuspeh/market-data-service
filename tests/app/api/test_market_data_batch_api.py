"""HTTP-level tests for the POST /market-data/batch endpoint.

The service is replaced by a stub, so no upstream (Polygon / Longbridge)
is contacted — these tests cover the endpoint's contract only.
"""
from __future__ import annotations

from datetime import date

import httpx
import pytest
from fastapi import FastAPI

from app.api import market_data as market_data_api
from app.api.market_data import router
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


class FakeService:
    """Records the batch calls and replays a canned outcome."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], date, date, bool]] = []
        self.fail: dict[str, Exception] = {}

    async def get_bars_batch(
        self,
        tickers: list[str],
        start: date,
        end: date,
        *,
        adjusted: bool = True,
    ) -> dict:
        self.calls.append((list(tickers), start, end, adjusted))
        results = []
        errors = []
        for ticker in tickers:
            exc = self.fail.get(ticker)
            if exc is not None:
                errors.append({"ticker": ticker, "error": exc})
            else:
                results.append(_bars_payload(ticker, start, end))
        return {"results": results, "errors": errors}


class FakeIntradayService:
    """Records the intraday batch calls and replays a canned outcome."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], date, date, Interval, bool]] = []

    async def get_bars_batch(
        self,
        tickers: list[str],
        start: date,
        end: date,
        interval: Interval,
        *,
        adjusted: bool = True,
    ) -> dict:
        self.calls.append((list(tickers), start, end, interval, adjusted))
        results = []
        errors = []
        for ticker in tickers:
            results.append(_bars_payload(ticker, start, end, interval=str(interval)))
        return {"results": results, "errors": errors}


@pytest.fixture
def service(app: FastAPI) -> FakeService:
    fake = FakeService()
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


async def test_batch_returns_bars_for_every_symbol(
    client: httpx.AsyncClient, service: FakeService
):
    response = await client.post(
        "/market-data/batch",
        json={"symbols": ["AAPL", "MSFT"], "from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["errors"] == []
    assert [r["ticker"] for r in body["results"]] == ["AAPL", "MSFT"]
    assert body["results"][0]["bars"][0]["close"] == 100.5
    assert body["results"][0]["from"] == "2026-11-01T00:00:00Z"
    assert body["results"][0]["to"] == "2026-11-13T00:00:00Z"


async def test_batch_isolates_a_failing_symbol(
    client: httpx.AsyncClient, service: FakeService
):
    service.fail["MSFT"] = PolygonError("Polygon HTTP 429 for MSFT")

    response = await client.post(
        "/market-data/batch",
        json={"symbols": ["AAPL", "MSFT"], "from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 200
    body = response.json()
    assert [r["ticker"] for r in body["results"]] == ["AAPL"]
    assert len(body["errors"]) == 1
    assert body["errors"][0]["ticker"] == "MSFT"
    assert body["errors"][0]["status_code"] == 502
    assert "Polygon HTTP 429" in body["errors"][0]["detail"]


async def test_batch_collapses_duplicate_symbols(
    client: httpx.AsyncClient, service: FakeService
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["aapl", "AAPL", " MSFT "],
            "from": "2026-11-01",
            "to": "2026-11-13",
        },
    )

    assert response.status_code == 200
    assert service.calls[0][0] == ["AAPL", "MSFT"]
    assert [r["ticker"] for r in response.json()["results"]] == ["AAPL", "MSFT"]


async def test_batch_defaults_to_today(
    client: httpx.AsyncClient, service: FakeService
):
    response = await client.post(
        "/market-data/batch",
        json={"symbols": ["AAPL"], "from": "2026-11-01"},
    )

    assert response.status_code == 200
    _symbols, start, end, _adjusted = service.calls[0]
    assert start == date(2026, 11, 1)
    assert end == market_data_api.Settings.now_ny_date()


async def test_batch_rejects_an_inverted_window(client: httpx.AsyncClient):
    response = await client.post(
        "/market-data/batch",
        json={"symbols": ["AAPL"], "from": "2026-11-13", "to": "2026-11-01"},
    )

    assert response.status_code == 400
    assert "on or after" in response.json()["detail"]


async def test_batch_rejects_an_empty_symbol_list(client: httpx.AsyncClient):
    response = await client.post(
        "/market-data/batch",
        json={"symbols": [], "from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 422


async def test_batch_reports_a_path_traversal_symbol_as_an_error(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["AAPL", "../etc"],
            "from": "2026-11-01",
            "to": "2026-11-13",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [r["ticker"] for r in body["results"]] == ["AAPL"]
    assert body["errors"][0]["ticker"] == "../etc"
    assert body["errors"][0]["status_code"] == 400
    assert "invalid ticker symbol" in body["errors"][0]["detail"]
    assert service.calls[0][0] == ["AAPL"]
    assert intraday_service.calls == []


async def test_batch_with_only_invalid_symbols_fetches_nothing(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["../etc"],
            "from": "2026-11-01",
            "to": "2026-11-13",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["results"] == []
    assert body["errors"][0]["ticker"] == "../etc"
    assert body["errors"][0]["status_code"] == 400
    assert service.calls == []
    assert intraday_service.calls == []


async def test_batch_rejects_a_missing_window(client: httpx.AsyncClient):
    response = await client.post("/market-data/batch", json={"symbols": ["AAPL"]})

    assert response.status_code == 422


async def test_batch_without_an_interval_uses_the_daily_service(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={"symbols": ["AAPL"], "from": "2026-11-01", "to": "2026-11-13"},
    )

    assert response.status_code == 200
    assert len(service.calls) == 1
    assert intraday_service.calls == []
    _symbols, start, end, adjusted = service.calls[0]
    assert start == date(2026, 11, 1)
    assert end == date(2026, 11, 13)
    assert adjusted is True


async def test_batch_intraday_interval_uses_the_intraday_service(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["AAPL", "MSFT"],
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
        },
    )

    assert response.status_code == 200
    assert service.calls == []
    assert len(intraday_service.calls) == 1
    symbols, start, end, interval, adjusted = intraday_service.calls[0]
    assert symbols == ["AAPL", "MSFT"]
    assert start == date(2026, 11, 1)
    assert end == date(2026, 11, 13)
    assert interval is Interval.MIN_5
    assert adjusted is True


async def test_batch_rejects_an_unknown_interval(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["AAPL"],
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "2h",
        },
    )

    assert response.status_code == 422
    assert service.calls == []
    assert intraday_service.calls == []


async def test_batch_unadjusted_passes_the_flag_to_the_daily_service(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["AAPL"],
            "from": "2026-11-01",
            "to": "2026-11-13",
            "adjusted": False,
        },
    )

    assert response.status_code == 200
    assert intraday_service.calls == []
    assert service.calls[0][3] is False


async def test_batch_unadjusted_passes_the_flag_to_the_intraday_service(
    client: httpx.AsyncClient,
    service: FakeService,
    intraday_service: FakeIntradayService,
):
    response = await client.post(
        "/market-data/batch",
        json={
            "symbols": ["AAPL"],
            "from": "2026-11-01",
            "to": "2026-11-13",
            "interval": "5m",
            "adjusted": False,
        },
    )

    assert response.status_code == 200
    assert service.calls == []
    assert intraday_service.calls[0][4] is False
