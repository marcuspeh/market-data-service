"""Tests for the Polygon async client."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.clients.polygon import PolygonClient, PolygonError
from app.services.intervals import Interval
from tests.conftest import FakeSettings


@pytest.fixture
def client(fake_settings: FakeSettings) -> PolygonClient:
    return PolygonClient(fake_settings)


def _ok_response(payload: dict) -> httpx.Response:
    request = httpx.Request("GET", "https://api.polygon.io/v2/aggs/ticker/X/range/1/day/a/b")
    return httpx.Response(200, json=payload, request=request)


def _error_response(
    status_code: int,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    request = httpx.Request("GET", "https://api.polygon.io/v2/aggs/ticker/X/range/1/day/a/b")
    return httpx.Response(
        status_code, json=payload or {}, headers=headers, request=request
    )


class TestUrlConstruction:
    async def test_builds_correct_url_and_params(self, client: PolygonClient):
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None):
            captured["url"] = url
            captured["params"] = params
            captured["headers"] = headers
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 8, 1)
            )

        assert captured["url"] == (
            "https://api.polygon.io/v2/aggs/ticker/AAPL/range"
            "/1/day/2026-07-01/2026-08-01"
        )
        assert captured["params"] == {
            "adjusted": "false",
            "sort": "asc",
            "limit": 5000,
        }
        assert captured["headers"]["Authorization"] == "Bearer test-key"

    async def test_builds_split_reference_url_and_params(
        self, client: PolygonClient
    ):
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None):
            captured["url"] = url
            captured["params"] = params
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_splits(
                "aapl", date(2026, 7, 1), date(2026, 8, 1)
            )

        assert captured["url"] == "https://api.polygon.io/stocks/v1/splits"
        assert captured["params"] == {
            "ticker": "AAPL",
            "execution_date.gte": "2026-07-01",
            "execution_date.lte": "2026-08-01",
            "sort": "execution_date",
            "order": "asc",
            "limit": 1000,
        }

    async def test_builds_dividend_reference_url_and_params(
        self, client: PolygonClient
    ):
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None):
            captured["url"] = url
            captured["params"] = params
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_dividends(
                "aapl", date(2026, 7, 1), date(2026, 8, 1)
            )

        assert captured["url"] == "https://api.polygon.io/stocks/v1/dividends"
        assert captured["params"] == {
            "ticker": "AAPL",
            "ex_dividend_date.gte": "2026-07-01",
            "ex_dividend_date.lte": "2026-08-01",
            "sort": "ex_dividend_date",
            "order": "asc",
            "limit": 1000,
        }


class TestResponseHandling:
    async def test_returns_results_on_ok(self, client: PolygonClient):
        payload = {"status": "OK", "results": [{"t": 1, "o": 1}]}
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_ok_response(payload))):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
        assert result == [{"t": 1, "o": 1}]

    async def test_returns_empty_list_when_no_results(self, client: PolygonClient):
        payload = {"status": "OK", "results": None}
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_ok_response(payload))):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
        assert result == []

    async def test_accepts_delayed_status(self, client: PolygonClient):
        payload = {"status": "DELAYED", "results": [{"t": 1}]}
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_ok_response(payload))):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
        assert result == [{"t": 1}]

    async def test_raises_on_error_status(self, client: PolygonClient):
        payload = {"status": "ERROR", "error": "bad ticker"}
        with patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=_ok_response(payload))):
            with pytest.raises(PolygonError, match="bad ticker"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )

    async def test_raises_on_http_error(self, client: PolygonClient):
        """HTTP failures surface as PolygonError so the API returns 502."""
        with patch.object(
            httpx.AsyncClient,
            "get",
            AsyncMock(return_value=_error_response(401)),
        ):
            with pytest.raises(PolygonError, match="HTTP 401"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )

    async def test_raises_on_transport_error(self, client: PolygonClient):
        with patch.object(
            httpx.AsyncClient,
            "get",
            AsyncMock(side_effect=httpx.ConnectError("boom")),
        ):
            with pytest.raises(PolygonError, match="failed"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )


class TestRetries:
    async def test_retries_429_and_honours_retry_after(
        self, client: PolygonClient, monkeypatch: pytest.MonkeyPatch
    ):
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("app.clients.polygon.asyncio.sleep", fake_sleep)
        responses = iter(
            [
                _error_response(429, headers={"Retry-After": "2"}),
                _ok_response({"status": "OK", "results": [{"t": 1}]}),
            ]
        )

        async def fake_get(self, url, **kwargs):
            return next(responses)

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )

        assert result == [{"t": 1}]
        assert sleeps == [2.0]

    async def test_transient_5xx_uses_exponential_backoff(
        self, client: PolygonClient, monkeypatch: pytest.MonkeyPatch
    ):
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("app.clients.polygon.asyncio.sleep", fake_sleep)
        responses = iter(
            [
                _error_response(503),
                _error_response(503),
                _error_response(503),
                _ok_response({"status": "OK", "results": [{"t": 1}]}),
            ]
        )

        async def fake_get(self, url, **kwargs):
            return next(responses)

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )

        assert result == [{"t": 1}]
        assert sleeps == [0.5, 1.0, 2.0]

    async def test_non_finite_retry_after_falls_back_to_backoff(
        self, client: PolygonClient, monkeypatch: pytest.MonkeyPatch
    ):
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr("app.clients.polygon.asyncio.sleep", fake_sleep)
        responses = iter(
            [
                _error_response(429, headers={"Retry-After": "NaN"}),
                _ok_response({"status": "OK", "results": [{"t": 1}]}),
            ]
        )

        async def fake_get(self, url, **kwargs):
            return next(responses)

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )

        assert result == [{"t": 1}]
        assert sleeps == [0.5]

    async def test_gives_up_after_max_retries(
        self, client: PolygonClient, monkeypatch: pytest.MonkeyPatch
    ):
        async def fake_sleep(delay: float) -> None:
            pass

        monkeypatch.setattr("app.clients.polygon.asyncio.sleep", fake_sleep)
        mock_get = AsyncMock(
            return_value=_error_response(
                429, headers={"Retry-After": "0"}
            )
        )

        with patch.object(httpx.AsyncClient, "get", mock_get):
            with pytest.raises(PolygonError, match="HTTP 429"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )

        from app.clients.polygon import MAX_RETRIES

        assert mock_get.call_count == MAX_RETRIES + 1

    async def test_client_errors_are_not_retried(
        self, client: PolygonClient, monkeypatch: pytest.MonkeyPatch
    ):
        async def fake_sleep(delay: float) -> None:
            raise AssertionError("401 must not be retried")

        monkeypatch.setattr("app.clients.polygon.asyncio.sleep", fake_sleep)
        mock_get = AsyncMock(return_value=_error_response(401))

        with patch.object(httpx.AsyncClient, "get", mock_get):
            with pytest.raises(PolygonError, match="HTTP 401"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )

        assert mock_get.call_count == 1


class TestPagination:
    async def test_follows_next_url_and_concatenates_results(
        self, client: PolygonClient
    ):
        page2 = "https://api.polygon.io/v2/aggs/ticker/AAPL/range/1/day/x/y?cursor=2"
        captured = []

        async def fake_get(self, url, *, params=None, headers=None):
            captured.append((url, params))
            if len(captured) == 1:
                return _ok_response(
                    {
                        "status": "OK",
                        "results": [{"t": 1, "c": 1.0}],
                        "next_url": page2,
                    }
                )
            return _ok_response({"status": "OK", "results": [{"t": 2, "c": 2.0}]})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )

        assert result == [{"t": 1, "c": 1.0}, {"t": 2, "c": 2.0}]
        assert captured[0][1]["adjusted"] == "false"
        # The second page carries its own query string — params are dropped.
        assert captured[1][0] == page2
        assert captured[1][1] is None

    async def test_next_page_keeps_the_cursor_in_the_url(
        self, client: PolygonClient
    ):
        """httpx replaces the query string when given ``params={}``.

        Passing ``params=None`` is what preserves the ``cursor`` that
        Polygon's ``next_url`` carries — otherwise page 1 is served again
        and the pagination loop never terminates.
        """
        page2 = (
            "https://api.polygon.io/v2/aggs/ticker/AAPL/range/1/day/x/y"
            "?cursor=eyJvZmZzZXQiOjEyM30&limit=5000&sort=asc&adjusted=false"
        )
        requested: list[str] = []

        async def fake_get(self, url, *, params=None, headers=None):
            requested.append(url)
            if len(requested) == 1:
                return _ok_response(
                    {"status": "OK", "results": [{"t": 1}], "next_url": page2}
                )
            return _ok_response({"status": "OK", "results": [{"t": 2}]})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )

        assert len(result) == 2
        assert requested[1] == page2

    async def test_repeated_next_url_raises_instead_of_looping(
        self, client: PolygonClient
    ):
        """A server that keeps returning the same next_url must not hang."""
        page2 = "https://api.polygon.io/v2/aggs/ticker/AAPL/range/1/day/x/y?cursor=same"

        async def fake_get(self, url, *, params=None, headers=None):
            return _ok_response(
                {"status": "OK", "results": [{"t": 1}], "next_url": page2}
            )

        with patch.object(httpx.AsyncClient, "get", fake_get):
            with pytest.raises(PolygonError, match="pagination loop"):
                await client.fetch_daily_bars(
                    "AAPL", date(2026, 7, 1), date(2026, 7, 2)
                )

    async def test_stops_when_next_url_is_absent(self, client: PolygonClient):
        with patch.object(
            httpx.AsyncClient,
            "get",
            AsyncMock(return_value=_ok_response({"status": "OK", "results": [{"t": 1}]})),
        ) as mock_get:
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
        assert mock_get.call_count == 1


class TestSharedHttpClient:
    """One HTTP client is reused for every upstream call."""

    async def test_one_client_serves_every_call(self, client: PolygonClient):
        with patch.object(
            httpx.AsyncClient,
            "get",
            AsyncMock(return_value=_ok_response({"status": "OK", "results": []})),
        ):
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
            shared = client._http()
            await client.fetch_splits("AAPL", date(2026, 7, 1), date(2026, 7, 2))
            await client.fetch_dividends("AAPL", date(2026, 7, 1), date(2026, 7, 2))

            assert client._http() is shared

    async def test_aclose_closes_the_client_and_drops_it(
        self, client: PolygonClient
    ):
        with patch.object(
            httpx.AsyncClient,
            "get",
            AsyncMock(return_value=_ok_response({"status": "OK", "results": []})),
        ):
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )
        shared = client._http()

        with patch.object(shared, "aclose", AsyncMock()) as mock_aclose:
            await client.aclose()
            mock_aclose.assert_awaited_once()

        # A later call builds a fresh client rather than reusing a closed one.
        assert client._http() is not shared

    async def test_aclose_is_a_no_op_before_any_call(self, client: PolygonClient):
        await client.aclose()


class TestIntradayBars:
    """The intraday aggregate path: URL, params, timeout and pagination."""

    async def test_builds_correct_url_and_params_for_5m(
        self, client: PolygonClient
    ):
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            captured["timeout"] = timeout
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_intraday_bars(
                "AAPL", Interval.MIN_5, date(2026, 12, 1), date(2026, 12, 10)
            )

        assert captured["url"] == (
            "https://api.polygon.io/v2/aggs/ticker/AAPL/range"
            "/5/minute/2026-12-01/2026-12-10"
        )
        assert captured["params"] == {
            "adjusted": "false",
            "sort": "asc",
            "limit": 50000,
        }

    async def test_builds_correct_url_and_params_for_1m(
        self, client: PolygonClient
    ):
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None, timeout=None):
            captured["url"] = url
            captured["params"] = params
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_intraday_bars(
                "AAPL", Interval.MIN_1, date(2026, 12, 1), date(2026, 12, 10)
            )

        assert captured["url"] == (
            "https://api.polygon.io/v2/aggs/ticker/AAPL/range"
            "/1/minute/2026-12-01/2026-12-10"
        )
        assert captured["params"]["limit"] == 50000
        assert captured["params"]["adjusted"] == "false"
        assert captured["params"]["sort"] == "asc"

    async def test_overrides_the_timeout_for_intraday_pages(
        self, client: PolygonClient
    ):
        """A 50k-bar page is ~10 MB and will not fit the 15 s default."""
        captured = {}

        async def fake_get(self, url, *, params=None, headers=None, timeout=None):
            captured["timeout"] = timeout
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_intraday_bars(
                "AAPL", Interval.MIN_5, date(2026, 12, 1), date(2026, 12, 10)
            )

        assert captured["timeout"] == 60.0

    async def test_daily_path_sends_no_timeout_override(
        self, client: PolygonClient
    ):
        """The daily request must not carry a ``timeout`` kwarg at all."""
        captured = {}

        async def fake_get(self, url, **kwargs):
            captured["kwargs"] = kwargs
            return _ok_response({"status": "OK", "results": []})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 8, 1)
            )

        assert "timeout" not in captured["kwargs"]
        assert captured["kwargs"]["params"] == {
            "adjusted": "false",
            "sort": "asc",
            "limit": 5000,
        }

    async def test_follows_next_url_and_concatenates_results(
        self, client: PolygonClient
    ):
        page2 = (
            "https://api.polygon.io/v2/aggs/ticker/AAPL/range/5/minute/x/y"
            "?cursor=2&limit=50000"
        )
        captured = []

        async def fake_get(self, url, *, params=None, headers=None, timeout=None):
            captured.append((url, params))
            if len(captured) == 1:
                return _ok_response(
                    {
                        "status": "OK",
                        "results": [{"t": 1, "c": 1.0}],
                        "next_url": page2,
                    }
                )
            return _ok_response({"status": "OK", "results": [{"t": 2, "c": 2.0}]})

        with patch.object(httpx.AsyncClient, "get", fake_get):
            result = await client.fetch_intraday_bars(
                "AAPL", Interval.MIN_5, date(2026, 12, 1), date(2026, 12, 10)
            )

        assert result == [{"t": 1, "c": 1.0}, {"t": 2, "c": 2.0}]
        assert captured[0][1]["limit"] == 50000
        # The second page carries its own query string — params are dropped.
        assert captured[1][0] == page2
        assert captured[1][1] is None


class TestMissingApiKey:
    async def test_raises_when_api_key_is_empty(self, fake_settings: FakeSettings):
        fake_settings.polygon_api_key = ""
        client = PolygonClient(fake_settings)
        with pytest.raises(PolygonError, match="POLYGON_API_KEY"):
            await client.fetch_daily_bars(
                "AAPL", date(2026, 7, 1), date(2026, 7, 2)
            )