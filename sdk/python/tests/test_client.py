"""Tests for MarketDataClient using httpx.MockTransport (no network)."""

from __future__ import annotations

import gzip
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from market_data_service_sdk import (
    ConstituentsNotFoundError,
    ConstituentsRangeNotFoundError,
    MarketDataClient,
    MarketDataServiceError,
    SyncMarketDataClient,
    UnsupportedSymbolError,
)


@pytest.mark.asyncio
async def test_get_constituents_returns_typed_snapshot() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "date": "2026-08-12",
                "source": "parquet",
                "constituents": ["NVDA", "AAPL", "MSFT"],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        snapshot = await client.get_constituents("SPY", date(2026, 8, 12))

    assert snapshot.symbol == "SPY"
    assert snapshot.date == date(2026, 8, 12)
    assert snapshot.constituents == ["NVDA", "AAPL", "MSFT"]
    assert snapshot.source == "parquet"
    assert seen["url"] == "http://localhost:3556/constituents?etf=SPY&date=2026-08-12"


@pytest.mark.asyncio
async def test_gzip_encoded_response_is_decoded() -> None:
    seen: dict[str, Any] = {}
    payload = {
        "symbol": "SPY",
        "date": "2026-08-12",
        "source": "parquet",
        "constituents": ["NVDA", "AAPL"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept_encoding"] = request.headers.get("accept-encoding", "")
        return httpx.Response(
            200,
            content=gzip.compress(json.dumps(payload).encode()),
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        snapshot = await client.get_constituents("SPY", date(2026, 8, 12))

    assert "gzip" in seen["accept_encoding"]
    assert snapshot.symbol == "SPY"
    assert snapshot.constituents == ["NVDA", "AAPL"]


@pytest.mark.asyncio
async def test_get_constituents_404_raises_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "nope"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(ConstituentsNotFoundError) as exc:
            await client.get_constituents("SPY", date(2026, 8, 12))

    assert exc.value.symbol == "SPY"
    assert exc.value.snapshot_date == date(2026, 8, 12)


@pytest.mark.asyncio
async def test_get_constituents_400_raises_unsupported_symbol() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"detail": "Symbol 'XYZ' is not supported."}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(UnsupportedSymbolError) as exc:
            await client.get_constituents("XYZ", date(2026, 8, 12))

    assert exc.value.symbol == "XYZ"


@pytest.mark.asyncio
async def test_get_constituents_500_raises_service_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(MarketDataServiceError):
            await client.get_constituents("SPY", date(2026, 8, 12))


@pytest.mark.asyncio
async def test_get_constituents_range_returns_typed_snapshots() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "from": "2026-08-10",
                "to": "2026-08-12",
                "source": "parquet",
                "snapshots": [
                    {
                        "date": "2026-08-10",
                        "constituents": ["NVDA", "AAPL"],
                    },
                    {
                        "date": "2026-08-12",
                        "constituents": ["NVDA", "MSFT"],
                    },
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_constituents_range(
            "SPY", from_=date(2026, 8, 10), to=date(2026, 8, 12)
        )

    assert result.symbol == "SPY"
    assert result.from_ == date(2026, 8, 10)
    assert result.to == date(2026, 8, 12)
    assert result.source == "parquet"
    assert result.snapshots[0].date == date(2026, 8, 10)
    assert result.snapshots[0].constituents == ["NVDA", "AAPL"]
    assert result.snapshots[1].constituents == ["NVDA", "MSFT"]
    assert (
        seen["url"]
        == "http://localhost:3556/constituents?etf=SPY&from=2026-08-10&to=2026-08-12"
    )


@pytest.mark.asyncio
async def test_get_constituents_range_omits_to_when_not_given() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "from": "2026-08-10",
                "to": "2026-08-31",
                "source": "parquet",
                "snapshots": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_constituents_range("SPY", date(2026, 8, 10))

    assert (
        seen["url"]
        == "http://localhost:3556/constituents?etf=SPY&from=2026-08-10"
    )


@pytest.mark.asyncio
async def test_get_constituents_range_inverted_raises_value_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("request should not be sent")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(ValueError, match="on or after"):
            await client.get_constituents_range(
                "SPY", date(2026, 8, 12), date(2026, 8, 10)
            )


def test_sync_client_get_constituents_range_inverted_raises_value_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("request should not be sent")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        with pytest.raises(ValueError, match="on or after"):
            client.get_constituents_range(
                "SPY", date(2026, 8, 12), date(2026, 8, 10)
            )


@pytest.mark.asyncio
async def test_get_constituents_range_404_raises_range_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "nope"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(ConstituentsRangeNotFoundError) as exc:
            await client.get_constituents_range(
                "SPY", date(2026, 8, 10), date(2026, 8, 12)
            )

    assert exc.value.symbol == "SPY"
    assert exc.value.from_ == date(2026, 8, 10)
    assert exc.value.to == date(2026, 8, 12)


def test_sync_client_get_constituents_range() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "from": "2026-08-10",
                "to": "2026-08-12",
                "source": "parquet",
                "snapshots": [
                    {
                        "date": "2026-08-12",
                        "constituents": ["NVDA"],
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        result = client.get_constituents_range(
            "SPY", date(2026, 8, 10), date(2026, 8, 12)
        )

    assert result.symbol == "SPY"
    assert result.from_ == date(2026, 8, 10)
    assert result.to == date(2026, 8, 12)
    assert result.snapshots[0].date == date(2026, 8, 12)
    assert result.snapshots[0].constituents == ["NVDA"]


@pytest.mark.asyncio
async def test_get_bars_returns_typed_bars() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [
                    {
                        "ticker": "AAPL",
                        "timestamp": 1786334400000,
                        "open": 306.83,
                        "high": 308.26,
                        "low": 304.61,
                        "close": 308.26,
                        "volume": 44812503.00883,
                        "vwap": 307.2588,
                        "trade_count": 925003,
                        "source": "cache",
                    },
                    {
                        "ticker": "AAPL",
                        "timestamp": 1787198400000,
                        "open": 317.46,
                        "high": 320.28,
                        "low": 315.96,
                        "close": 317.54,
                        "volume": 266731.0,
                        "vwap": 317.295,
                        "trade_count": 91062,
                        "source": "longbridge",
                    },
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars(
            "AAPL", from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert result.ticker == "AAPL"
    assert result.from_ == date(2026, 8, 10)
    assert result.to == date(2026, 8, 20)
    assert result.backfilled_bars == 0
    assert len(result.bars) == 2
    assert result.bars[0].source == "cache"
    assert result.bars[1].source == "longbridge"
    assert result.bars[0].vwap == 307.2588
    assert result.bars[0].trade_count == 925003
    assert (
        seen["url"]
        == "http://localhost:3556/market-data/AAPL?from=2026-08-10&to=2026-08-20"
    )


@pytest.mark.asyncio
async def test_get_bars_omits_to_when_not_given() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars("AAPL", from_=date(2026, 8, 10))

    assert "to=" not in seen["url"]


@pytest.mark.asyncio
async def test_get_bars_handles_null_vwap_and_trade_count() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-10",
                "backfilled_bars": 0,
                "bars": [
                    {
                        "ticker": "AAPL",
                        "timestamp": 1786334400000,
                        "open": 1.0,
                        "high": 2.0,
                        "low": 0.5,
                        "close": 1.5,
                        "volume": 100.0,
                        "vwap": None,
                        "trade_count": None,
                        "source": "cache",
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars(
            "AAPL", from_=date(2026, 8, 10), to=date(2026, 8, 10)
        )

    assert result.bars[0].vwap is None
    assert result.bars[0].trade_count is None


@pytest.mark.asyncio
async def test_get_bars_sends_the_interval() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "interval": "5m",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
            interval="5m",
        )

    assert "interval=5m" in seen["url"]
    assert result.interval == "5m"


@pytest.mark.asyncio
async def test_get_bars_omits_the_default_interval() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars(
            "AAPL", from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert "interval=" not in seen["url"]
    # A proxy that predates the field still decodes to the default.
    assert result.interval == "1d"


@pytest.mark.asyncio
async def test_get_bars_batch_sends_the_interval() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "ticker": "AAPL",
                        "from": "2026-08-10",
                        "to": "2026-08-20",
                        "interval": "1m",
                        "backfilled_bars": 0,
                        "bars": [],
                    }
                ],
                "errors": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars_batch(
            ["AAPL"], from_=date(2026, 8, 10), to=date(2026, 8, 20), interval="1m"
        )

    assert seen["body"]["interval"] == "1m"
    assert result.results[0].interval == "1m"


@pytest.mark.asyncio
async def test_get_bars_batch_omits_the_default_interval() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "ticker": "AAPL",
                        "from": "2026-08-10",
                        "to": "2026-08-20",
                        "backfilled_bars": 0,
                        "bars": [],
                    }
                ],
                "errors": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars_batch(
            ["AAPL"], from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert "interval" not in seen["body"]
    assert result.results[0].interval == "1d"


@pytest.mark.asyncio
async def test_get_bars_sends_unadjusted() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
            adjusted=False,
        )

    assert "adjusted=false" in seen["url"]


@pytest.mark.asyncio
async def test_get_bars_omits_the_default_adjusted() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars(
            "AAPL", from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert "adjusted" not in seen["url"]


@pytest.mark.asyncio
async def test_get_bars_batch_sends_unadjusted() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"results": [], "errors": []},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars_batch(
            ["AAPL"],
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
            adjusted=False,
        )

    assert seen["body"]["adjusted"] is False


@pytest.mark.asyncio
async def test_get_bars_batch_omits_the_default_adjusted() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"results": [], "errors": []},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars_batch(
            ["AAPL"], from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert "adjusted" not in seen["body"]


def test_sync_client_get_bars_sends_unadjusted() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
            adjusted=False,
        )

    assert "adjusted=false" in seen["url"]


def test_sync_client_get_bars_sends_the_interval() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-20",
                "interval": "15m",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        result = client.get_bars(
            "AAPL", from_=date(2026, 8, 10), to=date(2026, 8, 20), interval="15m"
        )

    assert "interval=15m" in seen["url"]
    assert result.interval == "15m"


@pytest.mark.asyncio
async def test_get_bars_500_raises_service_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"detail": "upstream error"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        with pytest.raises(MarketDataServiceError):
            await client.get_bars("AAPL", from_=date(2026, 8, 10))


@pytest.mark.asyncio
async def test_get_bars_batch_returns_results_and_errors() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "ticker": "AAPL",
                        "from": "2026-08-10T00:00:00Z",
                        "to": "2026-08-20T00:00:00Z",
                        "backfilled_bars": 0,
                        "bars": [],
                    }
                ],
                "errors": [
                    {
                        "ticker": "MSFT",
                        "status_code": 502,
                        "detail": "upstream error",
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_bars_batch(
            ["aapl", "MSFT"], from_=date(2026, 8, 10), to=date(2026, 8, 20)
        )

    assert seen["url"] == "http://localhost:3556/market-data/batch"
    assert seen["body"] == {
        "symbols": ["AAPL", "MSFT"],
        "from": "2026-08-10",
        "to": "2026-08-20",
    }
    assert [r.ticker for r in result.results] == ["AAPL"]
    assert result.errors[0].ticker == "MSFT"
    assert result.errors[0].status_code == 502
    assert result.errors[0].detail == "upstream error"


def test_sync_client_get_bars_batch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "ticker": "AAPL",
                        "from": "2026-08-10T00:00:00Z",
                        "to": "2026-08-10T00:00:00Z",
                        "backfilled_bars": 0,
                        "bars": [],
                    }
                ],
                "errors": [],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        result = client.get_bars_batch(["AAPL"], from_=date(2026, 8, 10))

    assert [r.ticker for r in result.results] == ["AAPL"]
    assert result.errors == []


@pytest.mark.asyncio
async def test_custom_base_url_is_used() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "symbol": "SPY",
                "date": "2026-08-12",
                "source": "parquet",
                "constituents": ["AAPL"],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(base_url="http://mds.internal:9000/", http_client=http)
        await client.get_constituents("SPY", date(2026, 8, 12))

    # Trailing slash should be stripped.
    assert seen["url"].startswith("http://mds.internal:9000/constituents?")


@pytest.mark.asyncio
async def test_ticker_is_url_escaped() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "ticker": "BRK.B",
                "from": "2026-08-10",
                "to": "2026-08-10",
                "backfilled_bars": 0,
                "bars": [],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        await client.get_bars("BRK.B", from_=date(2026, 8, 10))

    # httpx escapes the dot in path params; just assert the ticker round-tripped.
    assert "BRK.B" in seen["url"]


def test_sync_client_returns_same_shapes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "from": "2026-08-10",
                "to": "2026-08-10",
                "backfilled_bars": 1,
                "bars": [
                    {
                        "ticker": "AAPL",
                        "timestamp": 1786334400000,
                        "open": 1.0,
                        "high": 2.0,
                        "low": 0.5,
                        "close": 1.5,
                        "volume": 100.0,
                        "vwap": 1.25,
                        "trade_count": 10,
                        "source": "cache",
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        result = client.get_bars("AAPL", from_=date(2026, 8, 10))

    assert result.ticker == "AAPL"
    assert result.backfilled_bars == 1
    assert len(result.bars) == 1
    assert result.bars[0].close == 1.5


@pytest.mark.asyncio
async def test_get_market_calendar_returns_typed_session() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "date": "2026-11-27T00:00:00Z",
                "status": "early_close",
                "is_trading_day": True,
                "is_holiday": False,
                "is_early_close": True,
                "open": "2026-11-27T09:30:00-05:00",
                "close": "2026-11-27T13:00:00-05:00",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_market_calendar(date(2026, 11, 27))

    assert result.date == date(2026, 11, 27)
    assert result.status == "early_close"
    assert result.is_trading_day is True
    assert result.is_holiday is False
    assert result.is_early_close is True
    assert result.open == datetime(2026, 11, 27, 9, 30, tzinfo=timezone(timedelta(hours=-5)))
    assert result.close == datetime(2026, 11, 27, 13, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert seen["url"] == "http://localhost:3556/market-calendar?date=2026-11-27"


@pytest.mark.asyncio
async def test_get_market_calendar_handles_a_day_with_no_session() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "date": "2026-12-25T00:00:00Z",
                "status": "holiday",
                "is_trading_day": False,
                "is_holiday": True,
                "is_early_close": False,
                "open": None,
                "close": None,
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MarketDataClient(http_client=http)
        result = await client.get_market_calendar(date(2026, 12, 25))

    assert result.status == "holiday"
    assert result.is_trading_day is False
    assert result.is_holiday is True
    assert result.open is None
    assert result.close is None


def test_sync_client_get_market_calendar() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "date": "2026-11-14T00:00:00Z",
                "status": "weekend",
                "is_trading_day": False,
                "is_holiday": False,
                "is_early_close": False,
                "open": None,
                "close": None,
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        client = SyncMarketDataClient(http_client=http)
        result = client.get_market_calendar(date(2026, 11, 14))

    assert result.status == "weekend"
    assert result.is_holiday is False
    assert result.is_trading_day is False
