"""Tests for the LongbridgeClient TTL cache + single-flight behaviour."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from longbridge.openapi import AdjustType, Period, TradeSessions  # type: ignore[import-not-found]

from app.clients.longbridge import LongbridgeClient, LongbridgeError
from app.config.settings import NY_TZ, Settings, ny_from_ts, ny_now
from app.services.intervals import Interval
from tests.conftest import FakeSettings


def _bar(timestamp: int = 1) -> dict[str, Any]:
    return {
        "t": timestamp,
        "o": 100.0,
        "h": 101.0,
        "l": 99.0,
        "c": 100.5,
        "v": 1000.0,
        "vw": 100.2,
        "n": 10,
    }


def _make_client(
    settings: FakeSettings,
    *,
    ttl: float = 60.0,
) -> LongbridgeClient:
    """Build a client with a MagicMocked QuoteContext."""
    client = LongbridgeClient(settings, cache_ttl_seconds=ttl)
    client._ctx = MagicMock()
    return client


class TestCredentials:
    def test_ensure_ctx_passes_settings_credentials_to_config(
        self, fake_settings: FakeSettings
    ):
        client = LongbridgeClient(fake_settings)
        client._ctx = None  # force lazy construction
        with patch("app.clients.longbridge.Config") as config_cls:
            config_cls.from_apikey.return_value = MagicMock()
            with patch("app.clients.longbridge.QuoteContext") as qc:
                ctx = client._ensure_ctx()
        config_cls.from_apikey.assert_called_once_with(
            fake_settings.longbridge_app_key,
            fake_settings.longbridge_app_secret,
            fake_settings.longbridge_access_token,
            http_url=None,
        )
        qc.assert_called_once_with(config_cls.from_apikey.return_value)
        assert ctx is qc.return_value

    def test_cn_region_selects_the_china_endpoint(
        self, fake_settings: FakeSettings
    ):
        """``.env`` must be able to switch the SDK's endpoint region.

        The SDK reads ``LONGBRIDGE_REGION`` from ``os.environ``, which
        pydantic-settings never populates — so the region is translated
        to the endpoint URL and passed explicitly.
        """
        fake_settings.longbridge_region = "cn"
        client = LongbridgeClient(fake_settings)
        client._ctx = None
        with patch("app.clients.longbridge.Config") as config_cls:
            config_cls.from_apikey.return_value = MagicMock()
            with patch("app.clients.longbridge.QuoteContext") as qc:
                client._ensure_ctx()

        assert (
            config_cls.from_apikey.call_args.kwargs["http_url"]
            == "https://openapi.longbridge.cn"
        )

    def test_ensure_ctx_is_cached(self, fake_settings: FakeSettings):
        client = LongbridgeClient(fake_settings)
        client._ctx = None
        with patch("app.clients.longbridge.Config") as config_cls:
            config_cls.from_apikey.return_value = MagicMock()
            with patch("app.clients.longbridge.QuoteContext") as qc:
                first = client._ensure_ctx()
                second = client._ensure_ctx()
        assert first is second
        assert config_cls.from_apikey.call_count == 1
        assert qc.call_count == 1


class TestProbe:
    async def test_missing_credentials_raises(self):
        settings = Settings(_env_file=None)
        client = LongbridgeClient(settings)
        with pytest.raises(LongbridgeError, match="credentials"):
            await client.probe()

    async def test_probe_calls_minimal_daily_candle(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []

        await client.probe()

        client._ctx.candlesticks.assert_called_once_with(
            "AAPL.US", Period.Day, 1, AdjustType.NoAdjust
        )

    async def test_sdk_error_is_wrapped(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.side_effect = RuntimeError("transport down")

        with pytest.raises(LongbridgeError, match="probe failed: transport down"):
            await client.probe()


class TestUncachedPath:
    async def test_returns_last_bar(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings)

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            return _bar(timestamp=123)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]
        result = await client.fetch_today_bar("AAPL")
        assert result == _bar(timestamp=123)


class TestTtlCache:
    async def test_second_call_within_ttl_is_served_from_cache(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)

        call_count = 0

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return _bar(timestamp=call_count)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        r1 = await client.fetch_today_bar("AAPL")
        r2 = await client.fetch_today_bar("AAPL")

        assert r1 == r2
        assert call_count == 1

    async def test_cache_expires_after_ttl(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings, ttl=0.05)

        call_count = 0

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return _bar(timestamp=call_count)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        await client.fetch_today_bar("AAPL")  # call_count = 1
        await asyncio.sleep(0.1)  # > TTL
        await client.fetch_today_bar("AAPL")  # call_count = 2

        assert call_count == 2

    async def test_different_ticker_uses_fresh_entry(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)
        call_count = 0

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return _bar(timestamp=call_count)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        await client.fetch_today_bar("AAPL")
        await client.fetch_today_bar("MSFT")

        assert call_count == 2

    async def test_cached_none_value_is_respected(
        self, fake_settings: FakeSettings
    ):
        """A None result is cached so we don't hammer Longbridge."""
        client = _make_client(fake_settings, ttl=60.0)
        call_count = 0

        async def fake_run(self: LongbridgeClient, ticker: str) -> Any:
            nonlocal call_count
            call_count += 1
            return None

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        r1 = await client.fetch_today_bar("AAPL")
        r2 = await client.fetch_today_bar("AAPL")

        assert r1 is None
        assert r2 is None
        assert call_count == 1


class TestCachePruning:
    async def test_expired_entries_are_pruned_when_a_new_one_is_stored(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            return _bar(timestamp=1)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]
        client._cache[("OLD", date(2026, 1, 1))] = ("stale", 0.0)
        client._cache[("FRESH", date(2026, 1, 1))] = ("fresh", 1e18)

        await client.fetch_today_bar("AAPL")

        assert ("OLD", date(2026, 1, 1)) not in client._cache
        assert ("FRESH", date(2026, 1, 1)) in client._cache
        assert ("AAPL", LongbridgeClient._today_ny()) in client._cache


class TestShutdown:
    async def test_aclose_drops_the_quote_context(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        await client.aclose()
        assert client._ctx is None

    async def test_aclose_is_a_no_op_before_any_call(
        self, fake_settings: FakeSettings
    ):
        await LongbridgeClient(fake_settings).aclose()


class TestSingleFlight:
    async def test_concurrent_calls_collapse_to_one_request(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)
        active = 0
        max_active = 0
        call_count = 0

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            nonlocal active, max_active, call_count
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.05)
                call_count += 1
                return _bar(timestamp=call_count)
            finally:
                active -= 1

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        results = await asyncio.gather(
            client.fetch_today_bar("AAPL"),
            client.fetch_today_bar("AAPL"),
            client.fetch_today_bar("AAPL"),
        )

        assert all(r == results[0] for r in results)
        assert call_count == 1
        assert max_active == 1, "single-flight should serialize concurrent requests"


class TestErrorPropagation:
    async def test_error_is_raised_to_all_waiters(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings, ttl=60.0)

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            await asyncio.sleep(0.01)
            raise LongbridgeError("boom")

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        with pytest.raises(LongbridgeError, match="boom"):
            await client.fetch_today_bar("AAPL")

        # Inflight slot must clear so the next call can retry.
        assert client._inflight == {}
        assert client._cache == {}

    async def test_sdk_exception_is_wrapped_in_longbridge_error(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)

        def boom(*args, **kwargs):
            raise RuntimeError("transport down")

        client._ctx.candlesticks.side_effect = boom

        with pytest.raises(LongbridgeError, match="transport down"):
            await client._fetch_today_bar_uncached("AAPL")

    async def test_timeout_is_wrapped_in_longbridge_error(
        self, fake_settings: FakeSettings, monkeypatch: pytest.MonkeyPatch
    ):
        # Force wait_for to raise TimeoutError; SDK side is short-circuited.
        client = _make_client(fake_settings, ttl=60.0)

        async def fake_wait_for(awaitable, timeout):  # noqa: ARG001
            try:
                await awaitable
            except Exception:
                pass
            raise asyncio.TimeoutError()

        monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)

        with pytest.raises(LongbridgeError, match="timed out"):
            await client._fetch_today_bar_uncached("AAPL")


class TestUncachedRequestShape:
    async def test_uses_us_region_suffix_by_default(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        candle = MagicMock(open=1, high=2, low=0.5, close=1.5, volume=10, turnover=15)
        candle.timestamp = datetime(2026, 8, 21, tzinfo=timezone.utc)

        client._ctx.candlesticks.return_value = [candle]

        await client._fetch_today_bar_uncached("AAPL")

        call = client._ctx.candlesticks.call_args
        assert call.args[0] == "AAPL.US"

    async def test_already_suffixed_symbol_passes_through(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        candle = MagicMock(open=1, high=2, low=0.5, close=1.5, volume=10, turnover=15)
        candle.timestamp = datetime(2026, 8, 21, tzinfo=timezone.utc)

        client._ctx.candlesticks.return_value = [candle]

        await client._fetch_today_bar_uncached("700.HK")

        call = client._ctx.candlesticks.call_args
        assert call.args[0] == "700.HK"

    async def test_us_class_share_gets_us_region_appended(
        self, fake_settings: FakeSettings
    ):
        """BRK.B's dot is part of the OCC symbol, not a region suffix."""
        client = _make_client(fake_settings)
        candle = MagicMock(open=1, high=2, low=0.5, close=1.5, volume=10, turnover=15)
        candle.timestamp = datetime(2026, 8, 21, tzinfo=timezone.utc)

        client._ctx.candlesticks.return_value = [candle]

        await client._fetch_today_bar_uncached("BRK.B")

        call = client._ctx.candlesticks.call_args
        assert call.args[0] == "BRK.B.US"

    async def test_no_candles_returns_none(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []
        assert await client._fetch_today_bar_uncached("AAPL") is None

    async def test_live_bar_drops_turnover_from_vwap_field(
        self, fake_settings: FakeSettings
    ):
        """Longbridge's turnover is total notional, not per-share VWAP.

        The bar dict must surface volume as shares and leave vwap/trade_count
        as None so the cache-shape normalisation doesn't leak turnover into
        the vwap field.
        """
        from datetime import datetime, timezone

        client = _make_client(fake_settings)
        candle = MagicMock(
            open=1.0,
            high=2.0,
            low=0.5,
            close=1.5,
            volume=18_306_516,
            turnover=5_954_824_475.316,
        )
        # Must be today's session or the client rejects it.
        candle.timestamp = datetime.combine(
            LongbridgeClient._today_ny(), datetime.min.time(), tzinfo=NY_TZ
        ).astimezone(timezone.utc)

        client._ctx.candlesticks.return_value = [candle]

        result = await client._fetch_today_bar_uncached("AAPL")

        assert result is not None
        assert result["v"] == 18_306_516.0
        assert result["vw"] is None
        assert result["n"] is None

    async def test_bar_from_a_previous_session_is_rejected(
        self, fake_settings: FakeSettings
    ):
        """Before the open, the last candle belongs to an earlier session.

        Returning it would duplicate a date the cache already holds and
        leave the current session missing.
        """
        from datetime import datetime, timedelta, timezone

        client = _make_client(fake_settings)
        candle = MagicMock(open=1.0, high=2.0, low=0.5, close=1.5, volume=10, turnover=15)
        yesterday = LongbridgeClient._today_ny() - timedelta(days=1)
        candle.timestamp = datetime.combine(
            yesterday, datetime.min.time(), tzinfo=NY_TZ
        ).astimezone(timezone.utc)

        client._ctx.candlesticks.return_value = [candle]

        assert await client._fetch_today_bar_uncached("AAPL") is None


class TestCandleTimestamp:
    """The SDK returns naive timestamps holding the ET session date."""

    def test_naive_timestamp_keeps_its_session_date(self):
        """A naive ``2026-11-05 00:00`` is the Nov 5 session, not Nov 4.

        Reading it as UTC would shift the bar back a day, because 00:00 ET
        is 05:00 UTC and converting that back to ET lands on Nov 4.
        """
        candle = MagicMock()
        candle.timestamp = datetime(2026, 11, 5, 0, 0)

        ts_ms = LongbridgeClient._candle_ts_ms(candle)

        assert ny_from_ts(ts_ms) == date(2026, 11, 5)

    def test_naive_timestamp_is_anchored_to_et(self):
        """The epoch-ms must be NY midnight of that session date."""
        candle = MagicMock()
        candle.timestamp = datetime(2026, 11, 5, 0, 0)

        ts_ms = LongbridgeClient._candle_ts_ms(candle)

        expected = int(
            datetime(2026, 11, 5, tzinfo=NY_TZ).astimezone(timezone.utc).timestamp()
            * 1000
        )
        assert ts_ms == expected

    def test_aware_timestamp_is_converted_not_reinterpreted(self):
        """An aware timestamp already carries a real instant."""
        candle = MagicMock()
        candle.timestamp = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)

        ts_ms = LongbridgeClient._candle_ts_ms(candle)

        assert ny_from_ts(ts_ms) == date(2026, 11, 4)

    async def test_naive_candle_for_today_is_accepted(
        self, fake_settings: FakeSettings
    ):
        """The live bar must survive the today's-session check."""
        client = _make_client(fake_settings)
        candle = MagicMock(
            open=1.0, high=2.0, low=0.5, close=1.5, volume=10, turnover=15
        )
        candle.timestamp = datetime.combine(
            LongbridgeClient._today_ny(), datetime.min.time()
        )

        client._ctx.candlesticks.return_value = [candle]

        result = await client._fetch_today_bar_uncached("AAPL")

        assert result is not None
        assert ny_from_ts(result["t"]) == LongbridgeClient._today_ny()


class TestTodayNycTimezone:
    """Cache must key off the NY calendar date."""

    def test_today_ny_matches_now_ny_date(self) -> None:
        assert LongbridgeClient._today_ny() == Settings.now_ny_date()

    def test_today_ny_is_not_utc_when_ny_and_utc_disagree(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When ET and UTC fall on different calendar dates, ET wins."""
        fake_ny_now = datetime(2026, 8, 21, 23, 30, tzinfo=NY_TZ)

        class _FakeDatetime:
            @staticmethod
            def now(tz=None):
                if tz is None or tz == NY_TZ:
                    return fake_ny_now
                return fake_ny_now.astimezone(tz)

        monkeypatch.setattr("app.config.settings.datetime", _FakeDatetime)
        assert ny_now() == fake_ny_now
        assert LongbridgeClient._today_ny() == fake_ny_now.date()


def _candle(timestamp: datetime) -> MagicMock:
    """A fake Longbridge candle carrying an intraday timestamp."""
    candle = MagicMock(
        open=1.0, high=2.0, low=0.5, close=1.5, volume=100, turnover=150
    )
    candle.timestamp = timestamp
    return candle


class TestSessionBarsRequest:
    """``fetch_session_bars`` must speak Longbridge's intraday dialect."""

    @pytest.mark.parametrize(
        ("interval", "period"),
        [
            (Interval.MIN_1, Period.Min_1),
            (Interval.MIN_5, Period.Min_5),
            (Interval.MIN_15, Period.Min_15),
            (Interval.MIN_30, Period.Min_30),
        ],
    )
    async def test_each_interval_maps_to_its_period(
        self,
        fake_settings: FakeSettings,
        interval: Interval,
        period: Period,
    ):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []

        await client.fetch_session_bars("AAPL", interval, 10)

        call = client._ctx.candlesticks.call_args
        assert call.args[0] == "AAPL.US"
        assert call.args[1] == period

    async def test_trade_sessions_intraday_is_requested(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []

        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        call = client._ctx.candlesticks.call_args
        assert call.args[3] == AdjustType.NoAdjust
        assert call.args[4] == TradeSessions.Intraday

    async def test_count_below_the_cap_is_passed_through(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []

        await client.fetch_session_bars("AAPL", Interval.MIN_5, 78)

        assert client._ctx.candlesticks.call_args.args[2] == 78

    async def test_count_is_clamped_to_1000(self, fake_settings: FakeSettings):
        """Longbridge returns at most 1000 candles per request."""
        client = _make_client(fake_settings)
        client._ctx.candlesticks.return_value = []

        await client.fetch_session_bars("AAPL", Interval.MIN_1, 5000)

        assert client._ctx.candlesticks.call_args.args[2] == 1000


class TestSessionBarsCandles:
    """The candles come back in the Polygon raw shape."""

    async def test_timestamps_are_real_instants_not_ny_midnight(
        self, fake_settings: FakeSettings
    ):
        """An intraday bar keeps its clock time; the daily collapse would lose it."""
        client = _make_client(fake_settings)
        candle = _candle(datetime(2026, 11, 5, 10, 5))
        client._ctx.candlesticks.return_value = [candle]

        bars = await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        expected = int(
            datetime(2026, 11, 5, 10, 5, tzinfo=NY_TZ)
            .astimezone(timezone.utc)
            .timestamp()
            * 1000
        )
        assert bars[0]["t"] == expected
        assert bars[0]["t"] != LongbridgeClient._candle_ts_ms(candle)

    async def test_aware_timestamp_is_converted_not_reinterpreted(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings)
        candle = _candle(datetime(2026, 11, 5, 15, 5, tzinfo=timezone.utc))
        client._ctx.candlesticks.return_value = [candle]

        bars = await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        expected = int(
            datetime(2026, 11, 5, 15, 5, tzinfo=timezone.utc).timestamp() * 1000
        )
        assert bars[0]["t"] == expected

    async def test_bar_shape(self, fake_settings: FakeSettings):
        client = _make_client(fake_settings)
        candle = _candle(datetime(2026, 11, 5, 10, 5))
        client._ctx.candlesticks.return_value = [candle]

        bars = await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        assert bars == [
            {
                "t": bars[0]["t"],
                "o": 1.0,
                "h": 2.0,
                "l": 0.5,
                "c": 1.5,
                "v": 100.0,
                "vw": None,
                "n": None,
            }
        ]


class TestSessionBarsCache:
    """The intraday cache is keyed by ticker, interval, session date and count."""

    async def test_second_call_within_ttl_is_served_from_cache(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)
        client._ctx.candlesticks.return_value = [
            _candle(datetime(2026, 11, 5, 10, 5))
        ]

        r1 = await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)
        r2 = await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        assert r1 == r2
        assert client._ctx.candlesticks.call_count == 1

    async def test_a_different_interval_is_a_different_entry(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)
        client._ctx.candlesticks.return_value = [
            _candle(datetime(2026, 11, 5, 10, 5))
        ]

        await client.fetch_session_bars("AAPL", Interval.MIN_1, 10)
        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        assert client._ctx.candlesticks.call_count == 2

    async def test_a_different_count_is_a_different_entry(
        self, fake_settings: FakeSettings
    ):
        client = _make_client(fake_settings, ttl=60.0)
        client._ctx.candlesticks.return_value = [
            _candle(datetime(2026, 11, 5, 10, 5))
        ]

        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)
        await client.fetch_session_bars("AAPL", Interval.MIN_5, 11)

        assert client._ctx.candlesticks.call_count == 2

    async def test_a_different_day_is_a_different_entry(
        self, fake_settings: FakeSettings, monkeypatch: pytest.MonkeyPatch
    ):
        client = _make_client(fake_settings, ttl=60.0)
        client._ctx.candlesticks.return_value = [
            _candle(datetime(2026, 11, 5, 10, 5))
        ]
        monkeypatch.setattr(
            LongbridgeClient, "_today_ny", staticmethod(lambda: date(2026, 11, 5))
        )
        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        monkeypatch.setattr(
            LongbridgeClient, "_today_ny", staticmethod(lambda: date(2026, 11, 6))
        )
        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        assert client._ctx.candlesticks.call_count == 2

    async def test_daily_and_intraday_entries_do_not_collide(
        self, fake_settings: FakeSettings
    ):
        """The daily key is ``(ticker, today)``; the intraday one adds the interval."""
        client = _make_client(fake_settings, ttl=60.0)
        client._ctx.candlesticks.return_value = [
            _candle(datetime(2026, 11, 5, 10, 5))
        ]

        async def fake_run(self: LongbridgeClient, ticker: str) -> dict[str, Any]:
            return _bar(timestamp=1)

        client._fetch_today_bar_uncached = fake_run.__get__(client)  # type: ignore[method-assign]

        await client.fetch_today_bar("AAPL")
        await client.fetch_session_bars("AAPL", Interval.MIN_5, 10)

        assert len(client._cache) == 2
        assert ("AAPL", LongbridgeClient._today_ny()) in client._cache
        assert (
            "AAPL",
            Interval.MIN_5,
            LongbridgeClient._today_ny(),
            10,
        ) in client._cache
