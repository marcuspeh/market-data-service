"""Tests for the intraday read path against real parquet stores."""
from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.clients.polygon import PolygonError
from app.config.settings import NY_TZ, Settings
from app.services.corporate_actions_store import CorporateActionsStore
from app.services.intervals import Interval
from app.services.intraday_bars_service import (
    EMPTY_SESSION_TTL_SECONDS,
    IntradayBarsService,
)
from app.services.intraday_bars_store import IntradayBarsStore
from app.services.market_bars_store import MarketBarsStore
from app.services.market_calendar import MarketCalendar
from app.services.market_data_service import LOOKBACK, MarketDataService
from tests.conftest import FakeSettings

#: A regular Monday session used as "today" by every test, so the
#: intraday path's "has the session opened?" check is deterministic.
TODAY = date(2026, 12, 14)

#: Noon on that session — the market is open.
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=NY_TZ)

#: The Friday after Thanksgiving — a shortened session closing at 13:00.
EARLY_CLOSE = date(2026, 11, 27)

#: The Mondays after the 2026 daylight-saving changes.
DST_SESSIONS = [date(2026, 3, 9), date(2026, 11, 2)]


def _ts_for_ny(day: date, hour: int = 10, minute: int = 0) -> int:
    """Epoch-ms for a wall-clock time on ``day`` in US/Eastern."""
    return int(
        datetime(day.year, day.month, day.day, hour, minute, tzinfo=NY_TZ)
        .astimezone(UTC)
        .timestamp()
        * 1000
    )


def _bar(timestamp: int, close: float = 100.0) -> dict[str, Any]:
    """Raw Polygon.io bar shape (uses 't', 'o', etc.)."""
    return {
        "t": timestamp,
        "o": close,
        "h": close,
        "l": close,
        "c": close,
        "v": 1000.0,
        "vw": None,
        "n": None,
    }


def _daily_bars(
    calendar: MarketCalendar, start: date, end: date
) -> list[dict[str, Any]]:
    """One daily bar per session — what the daily path's upstream holds."""
    return [
        _bar(_ts_for_ny(session, 23, 30))
        for session in calendar.sessions_in_range(start, end)
    ]


def _session_bars(
    calendar: MarketCalendar,
    session: date,
    interval: Interval,
    *,
    minutes: int | None = None,
    base_close: float = 100.0,
    last_close: float | None = None,
) -> list[dict[str, Any]]:
    """Bars at the interval's stride across a session.

    ``minutes`` overrides the length of the window the bars cover: the
    upstream is then made to publish a full regular session even on an
    early close, so the filter is the thing under test.

    ``last_close`` overrides the session's *last* bar — the close a
    dividend is sized against.
    """
    open_dt, close_dt = calendar.session_times(session)  # type: ignore[misc]
    start_ms = int(open_dt.timestamp() * 1000)
    end_ms = int(close_dt.timestamp() * 1000)
    if minutes is not None:
        end_ms = start_ms + minutes * 60_000

    bars: list[dict[str, Any]] = []
    timestamp = start_ms
    while timestamp < end_ms:
        bars.append(_bar(timestamp, base_close))
        timestamp += interval.duration_ms
    if last_close is not None and bars:
        bars[-1] = _bar(bars[-1]["t"], last_close)
    return bars


def _bars_for(
    calendar: MarketCalendar,
    sessions: list[date],
    interval: Interval,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """The bars of every session in ``sessions``."""
    bars: list[dict[str, Any]] = []
    for session in sessions:
        bars.extend(_session_bars(calendar, session, interval, **kwargs))
    return bars


def _split(day: date, split_from: float, split_to: float) -> dict[str, Any]:
    return {
        "date": day,
        "kind": "split",
        "split_from": split_from,
        "split_to": split_to,
        "cash_amount": None,
    }


def _dividend(day: date, cash: float) -> dict[str, Any]:
    return {
        "date": day,
        "kind": "dividend",
        "split_from": None,
        "split_to": None,
        "cash_amount": cash,
    }


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze "today" and "now" so the session checks are deterministic."""
    monkeypatch.setattr(Settings, "now_ny_date", staticmethod(lambda: TODAY))
    monkeypatch.setattr(
        "app.services.intraday_bars_service.ny_now", lambda: NOW
    )


@pytest.fixture
def calendar(fake_settings: FakeSettings) -> MarketCalendar:
    return MarketCalendar(fake_settings.market_calendar_name)


@pytest.fixture
def store(tmp_path: Path) -> IntradayBarsStore:
    return IntradayBarsStore(tmp_path / "market_intraday")


@pytest.fixture
def daily_store(tmp_path: Path) -> MarketBarsStore:
    return MarketBarsStore(tmp_path / "market")


@pytest.fixture
def actions_store(tmp_path: Path) -> CorporateActionsStore:
    return CorporateActionsStore(tmp_path / "corporate_actions")


@pytest.fixture
def daily_polygon(calendar: MarketCalendar) -> MagicMock:
    """The daily path's Polygon: a daily bar for every session."""
    polygon = MagicMock()
    polygon.fetch_daily_bars = AsyncMock(
        side_effect=lambda ticker, first, last: _daily_bars(
            calendar, first, last
        )
    )
    polygon.fetch_splits = AsyncMock(return_value=[])
    polygon.fetch_dividends = AsyncMock(return_value=[])
    return polygon


@pytest.fixture
def daily_longbridge() -> MagicMock:
    longbridge = MagicMock()
    longbridge.fetch_today_bar = AsyncMock(return_value=None)
    return longbridge


@pytest.fixture
def daily_service(
    fake_settings: FakeSettings,
    daily_store: MarketBarsStore,
    actions_store: CorporateActionsStore,
    daily_polygon: MagicMock,
    daily_longbridge: MagicMock,
) -> MarketDataService:
    return MarketDataService(
        fake_settings,
        store=daily_store,
        actions_store=actions_store,
        polygon=daily_polygon,
        longbridge=daily_longbridge,
    )


@pytest.fixture
def intraday_polygon(calendar: MarketCalendar) -> MagicMock:
    """The intraday path's Polygon: a bar for every session it is asked for."""
    polygon = MagicMock()
    polygon.fetch_intraday_bars = AsyncMock(
        side_effect=lambda ticker, interval, first, last: _bars_for(
            calendar,
            calendar.sessions_in_range(first, last),
            interval,
        )
    )
    return polygon


@pytest.fixture
def intraday_longbridge() -> MagicMock:
    longbridge = MagicMock()
    longbridge.fetch_session_bars = AsyncMock(return_value=[])
    return longbridge


@pytest.fixture
def service(
    fake_settings: FakeSettings,
    daily_service: MarketDataService,
    store: IntradayBarsStore,
    intraday_polygon: MagicMock,
    intraday_longbridge: MagicMock,
    calendar: MarketCalendar,
) -> IntradayBarsService:
    return IntradayBarsService(
        fake_settings,
        daily=daily_service,
        store=store,
        polygon=intraday_polygon,
        longbridge=intraday_longbridge,
        calendar=calendar,
    )


class TestValidation:
    async def test_to_before_from_raises(self, service: IntradayBarsService):
        with pytest.raises(ValueError, match="after 'from'"):
            await service.get_bars(
                "AAPL", date(2026, 1, 5), date(2026, 1, 1), Interval.MIN_5
            )

    async def test_ticker_is_uppercased(self, service: IntradayBarsService):
        result = await service.get_bars(
            "aapl", TODAY, TODAY, Interval.MIN_5
        )
        assert result["ticker"] == "AAPL"
        assert result["interval"] == "5m"


class TestCap:
    async def test_an_over_cap_window_is_rejected_before_any_upstream_call(
        self,
        service: IntradayBarsService,
        fake_settings: FakeSettings,
        intraday_polygon: MagicMock,
        daily_polygon: MagicMock,
    ):
        fake_settings.intraday_max_bars = 100
        start = TODAY - timedelta(days=5)
        end = TODAY - timedelta(days=1)

        with pytest.raises(ValueError, match=r"1m.*100-bar limit"):
            await service.get_bars("AAPL", start, end, Interval.MIN_1)

        intraday_polygon.fetch_intraday_bars.assert_not_called()
        daily_polygon.fetch_daily_bars.assert_not_called()

    async def test_a_window_at_the_limit_is_accepted(
        self,
        service: IntradayBarsService,
        fake_settings: FakeSettings,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=5)
        end = TODAY - timedelta(days=1)
        sessions = calendar.sessions_in_range(start, end)
        fake_settings.intraday_max_bars = len(sessions) * 390

        result = await service.get_bars("AAPL", start, end, Interval.MIN_1)

        assert result["bars"]
        assert len(result["bars"]) == len(sessions) * 390

    async def test_today_counts_only_the_elapsed_bars(
        self,
        service: IntradayBarsService,
        fake_settings: FakeSettings,
        calendar: MarketCalendar,
    ):
        """A mid-session today has not produced its full session of bars yet."""
        start = TODAY - timedelta(days=5)
        sessions = calendar.sessions_in_range(start, TODAY)
        complete_sessions = len(sessions) - 1
        # NOW is 12:00 ET, 150 minutes after the open: 150 one-minute bars.
        fake_settings.intraday_max_bars = complete_sessions * 390 + 150

        result = await service.get_bars("AAPL", start, TODAY, Interval.MIN_1)

        assert len(result["bars"]) == complete_sessions * 390


class TestBackfill:
    async def test_a_cold_cache_is_fetched_and_persisted(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        store: IntradayBarsStore,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        sessions = calendar.sessions_in_range(start, end)

        result = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        intraday_polygon.fetch_intraday_bars.assert_called_once()
        assert store.cached_sessions("AAPL", Interval.MIN_5, start, end) == (
            sessions
        )
        # A regular session holds 78 five-minute bars.
        assert len(result["bars"]) == len(sessions) * 78
        # The lookback is fetched and persisted too — it is what sizes a
        # dividend that opens the window.
        assert result["backfilled_bars"] == len(
            store.read_range("AAPL", Interval.MIN_5, start - LOOKBACK, end)
        )
        assert all(b["source"] == "cache" for b in result["bars"])

    async def test_a_second_identical_request_makes_no_polygon_call(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
    ):
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)

        first = await service.get_bars("AAPL", start, end, Interval.MIN_5)
        second = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert intraday_polygon.fetch_intraday_bars.call_count == 1
        assert second["backfilled_bars"] == 0
        assert [b["timestamp"] for b in first["bars"]] == [
            b["timestamp"] for b in second["bars"]
        ]

    async def test_missing_sessions_are_grouped_into_spans(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        store: IntradayBarsStore,
        calendar: MarketCalendar,
    ):
        """Two separated groups of missing sessions cost two calls."""
        start = TODAY - timedelta(days=10)
        end = TODAY - timedelta(days=1)
        sessions = calendar.sessions_in_range(start - LOOKBACK, end)

        # Everything is cached but two groups of two sessions.
        covered = [
            s
            for i, s in enumerate(sessions)
            if i not in (4, 5, 9, 10)
        ]
        store.write_bars(
            "AAPL",
            Interval.MIN_5,
            _bars_for(calendar, covered, Interval.MIN_5),
        )

        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        calls = intraday_polygon.fetch_intraday_bars.call_args_list
        assert len(calls) == 2
        fetched = [(call.args[2], call.args[3]) for call in calls]
        assert fetched == [(sessions[4], sessions[5]), (sessions[9], sessions[10])]

    async def test_a_failure_part_way_through_a_span_writes_nothing(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        store: IntradayBarsStore,
    ):
        """A span is written whole or not at all."""
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        intraday_polygon.fetch_intraday_bars = AsyncMock(
            side_effect=PolygonError("Polygon HTTP 502 for AAPL")
        )

        with pytest.raises(PolygonError, match="502"):
            await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert store.cached_sessions("AAPL", Interval.MIN_5, start, end) == []
        assert store.list_months("AAPL", Interval.MIN_5) == []


class TestConfirmedEmpty:
    async def test_an_empty_session_is_not_refetched_within_the_ttl(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        calendar: MarketCalendar,
    ):
        """The upstream has nothing for a session; asking again is waste."""
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        sessions = calendar.sessions_in_range(start, end)
        empty = sessions[-1]

        def fetch(
            ticker: str, interval: Interval, first: date, last: date
        ) -> list[dict[str, Any]]:
            return _bars_for(
                calendar,
                [
                    s
                    for s in calendar.sessions_in_range(first, last)
                    if s != empty
                ],
                interval,
            )

        intraday_polygon.fetch_intraday_bars = AsyncMock(side_effect=fetch)

        await service.get_bars("AAPL", start, end, Interval.MIN_5)
        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert intraday_polygon.fetch_intraday_bars.call_count == 1

    async def test_an_empty_session_is_refetched_once_the_ttl_expired(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        sessions = calendar.sessions_in_range(start, end)
        empty = sessions[-1]

        def fetch(
            ticker: str, interval: Interval, first: date, last: date
        ) -> list[dict[str, Any]]:
            return _bars_for(
                calendar,
                [
                    s
                    for s in calendar.sessions_in_range(first, last)
                    if s != empty
                ],
                interval,
            )

        intraday_polygon.fetch_intraday_bars = AsyncMock(side_effect=fetch)

        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        # The confirmation goes stale.
        stamp, empty_sessions = service._empty_sessions[("AAPL", Interval.MIN_5)]
        service._empty_sessions[("AAPL", Interval.MIN_5)] = (
            stamp - 400.0,
            empty_sessions,
        )

        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert intraday_polygon.fetch_intraday_bars.call_count == 2


class TestEmptySessionCachePruning:
    async def test_stale_entries_are_pruned_on_write(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
    ):
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        stale_at = time.monotonic() - EMPTY_SESSION_TTL_SECONDS - 1.0
        service._empty_sessions[("OLD", Interval.MIN_1)] = (
            stale_at,
            frozenset(),
        )
        fresh_at = time.monotonic()
        service._empty_sessions[("FRESH", Interval.MIN_1)] = (
            fresh_at,
            frozenset(),
        )

        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert ("FRESH", Interval.MIN_1) in service._empty_sessions

        assert ("OLD", Interval.MIN_1) not in service._empty_sessions
        assert ("AAPL", Interval.MIN_5) in service._empty_sessions

    async def test_aclose_closes_both_upstream_clients(
        self, service: IntradayBarsService
    ):
        service._polygon = MagicMock()
        service._longbridge = MagicMock()
        service._polygon.aclose = AsyncMock()
        service._longbridge.aclose = AsyncMock()

        await service.aclose()

        service._polygon.aclose.assert_awaited_once()
        service._longbridge.aclose.assert_awaited_once()


class TestRegularHours:
    async def test_extended_hours_bars_are_dropped_before_they_are_written(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        store: IntradayBarsStore,
        calendar: MarketCalendar,
    ):
        """Polygon publishes extended hours; only the session is served."""
        start = TODAY - timedelta(days=6)
        end = TODAY - timedelta(days=2)
        session = calendar.sessions_in_range(start, end)[0]
        open_dt, close_dt = calendar.session_times(session)  # type: ignore[misc]
        open_ms = int(open_dt.timestamp() * 1000)
        close_ms = int(close_dt.timestamp() * 1000)

        regular = _session_bars(calendar, session, Interval.MIN_5)
        bars = (
            [_bar(open_ms - 30 * 60_000)]  # pre-market
            + regular
            + [_bar(close_ms)]  # after-hours
        )
        intraday_polygon.fetch_intraday_bars = AsyncMock(return_value=bars)

        await service.get_bars("AAPL", start, end, Interval.MIN_5)

        cached = store.read_range("AAPL", Interval.MIN_5, start, end)
        assert len(cached) == len(regular)
        assert all(
            open_ms <= row["bar_start"] < close_ms for row in cached
        )

    @pytest.mark.parametrize(
        "interval, expected",
        [
            (Interval.MIN_1, 210),
            (Interval.MIN_5, 42),
            (Interval.MIN_15, 14),
            (Interval.MIN_30, 7),
        ],
    )
    async def test_an_early_close_holds_fewer_bars(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        calendar: MarketCalendar,
        interval: Interval,
        expected: int,
    ):
        """A shortened session closes at 13:00, so it holds fewer bars."""
        intraday_polygon.fetch_intraday_bars = AsyncMock(
            side_effect=lambda ticker, iv, first, last: _bars_for(
                calendar,
                calendar.sessions_in_range(first, last),
                iv,
                minutes=390,
            )
        )

        result = await service.get_bars(
            "AAPL", EARLY_CLOSE, EARLY_CLOSE, interval
        )

        assert len(result["bars"]) == expected

    @pytest.mark.parametrize("session", DST_SESSIONS)
    async def test_a_daylight_saving_session_holds_a_full_session(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        calendar: MarketCalendar,
        session: date,
    ):
        """The offset changes, the session's length does not."""
        intraday_polygon.fetch_intraday_bars = AsyncMock(
            side_effect=lambda ticker, iv, first, last: _bars_for(
                calendar,
                calendar.sessions_in_range(first, last),
                iv,
            )
        )

        result = await service.get_bars("AAPL", session, session, Interval.MIN_1)

        assert len(result["bars"]) == 390
        open_dt, close_dt = calendar.session_times(session)  # type: ignore[misc]
        assert int(close_dt.timestamp() * 1000) - int(
            open_dt.timestamp() * 1000
        ) == 390 * 60_000
        starts = [b["timestamp"] - 60_000 for b in result["bars"]]
        assert starts == sorted(starts)
        assert all(b - a == 60_000 for a, b in pairwise(starts))


class TestLiveBars:
    async def test_no_longbridge_call_before_the_open(
        self,
        service: IntradayBarsService,
        intraday_longbridge: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(
            "app.services.intraday_bars_service.ny_now",
            lambda: datetime(2026, 12, 14, 8, 0, tzinfo=NY_TZ),
        )

        result = await service.get_bars("AAPL", TODAY, TODAY, Interval.MIN_5)

        intraday_longbridge.fetch_session_bars.assert_not_called()
        assert result["bars"] == []

    @pytest.mark.parametrize(
        "closed_day",
        [date(2026, 12, 12), date(2026, 11, 26)],  # a Saturday, Thanksgiving
    )
    async def test_no_longbridge_call_on_a_day_the_exchange_did_not_trade(
        self,
        service: IntradayBarsService,
        intraday_longbridge: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        closed_day: date,
    ):
        """A weekend or a holiday holds no session, so it holds no bars."""
        monkeypatch.setattr(
            Settings, "now_ny_date", staticmethod(lambda: closed_day)
        )
        monkeypatch.setattr(
            "app.services.intraday_bars_service.ny_now",
            lambda: datetime(
                closed_day.year, closed_day.month, closed_day.day,
                12, 0, tzinfo=NY_TZ,
            ),
        )

        result = await service.get_bars(
            "AAPL", closed_day, closed_day, Interval.MIN_5
        )

        intraday_longbridge.fetch_session_bars.assert_not_called()
        assert result["bars"] == []

    async def test_the_live_bars_are_appended_and_never_persisted(
        self,
        service: IntradayBarsService,
        intraday_longbridge: MagicMock,
        store: IntradayBarsStore,
    ):
        start = TODAY - timedelta(days=3)
        intraday_longbridge.fetch_session_bars = AsyncMock(
            return_value=[
                _bar(_ts_for_ny(TODAY, 10, 0)),
                _bar(_ts_for_ny(TODAY, 11, 0)),
            ]
        )

        result = await service.get_bars("AAPL", start, TODAY, Interval.MIN_5)

        live = [b for b in result["bars"] if b["source"] == "longbridge"]
        assert len(live) == 2
        assert all(b["date"] == TODAY for b in live)
        # 12:00 is 150 minutes into the session: 30 completed five-minute
        # bars, plus one extra for the forming candle.
        intraday_longbridge.fetch_session_bars.assert_awaited_once_with(
            "AAPL", Interval.MIN_5, 31
        )
        # Today is never persisted.
        assert store.cached_sessions("AAPL", Interval.MIN_5, TODAY, TODAY) == []


class TestEras:
    async def test_only_the_served_era_is_fetched_and_returned(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        daily_polygon: MagicMock,
        calendar: MarketCalendar,
    ):
        """A window spanning two issuers serves the last one only."""
        start = TODAY - timedelta(days=120)
        end = TODAY - timedelta(days=1)
        sessions = calendar.sessions_in_range(start, end)
        assert len(sessions) > 30

        first_era = sessions[:2]
        last_era = sessions[-2:]

        # The upstream holds two runs of history and nothing between them.
        daily_polygon.fetch_daily_bars = AsyncMock(
            side_effect=lambda ticker, first, last: [
                bar
                for session in first_era + last_era
                for bar in [_bar(_ts_for_ny(session, 23, 30))]
            ]
        )

        result = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        assert result["truncated"] is True
        assert len(result["segments"]) == 2
        assert result["served_segment"]["start"] == last_era[0]
        assert {b["date"] for b in result["bars"]} <= set(last_era)
        # Only the served era is asked of the upstream.
        intraday_polygon.fetch_intraday_bars.assert_called_once()
        assert intraday_polygon.fetch_intraday_bars.call_args.args[2:] == (
            last_era[0],
            last_era[1],
        )


class TestAdjustments:
    async def test_a_dividend_at_the_window_start_is_sized_off_the_lookback(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        actions_store: CorporateActionsStore,
        store: IntradayBarsStore,
        calendar: MarketCalendar,
    ):
        """The ex-date opens the window; its prior close is in the lookback.

        The dividend on the window's first session leaves that session's
        bars alone. Its drop is sized off the close that preceded it — a
        session the window never reaches — so the lookback has to be
        fetched and priced.
        """
        start = TODAY - timedelta(days=7)
        end = TODAY - timedelta(days=6)
        sessions = calendar.sessions_in_range(start - LOOKBACK, end)
        window = calendar.sessions_in_range(start, end)
        index = sessions.index(window[0])
        prior = sessions[index - 1]

        def fetch(
            ticker: str, interval: Interval, first: date, last: date
        ) -> list[dict[str, Any]]:
            bars: list[dict[str, Any]] = []
            for session in calendar.sessions_in_range(first, last):
                if session == prior:
                    # Only the session's *last* bar is the prior close.
                    bars.extend(
                        _session_bars(
                            calendar,
                            session,
                            interval,
                            base_close=500.0,
                            last_close=100.0,
                        )
                    )
                else:
                    bars.extend(
                        _session_bars(calendar, session, interval)
                    )
            return bars

        intraday_polygon.fetch_intraday_bars = AsyncMock(side_effect=fetch)
        actions_store.upsert("AAPL", [_dividend(start, 2.0)])

        result = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        bars = {b["date"]: b for b in result["bars"]}
        # The ex-date's own dividend leaves its bars alone.
        assert bars[start]["close"] == pytest.approx(100.0)
        # The lookback was fetched: it is what the drop is sized against.
        fetched = intraday_polygon.fetch_intraday_bars.call_args.args[2:]
        assert fetched[0] <= prior
        assert prior in store.cached_sessions(
            "AAPL", Interval.MIN_5, prior, prior
        )

        # A wider window shows what the lookback made possible: the
        # session before the ex-date is priced off its last close (100,
        # not 500).
        wider = await service.get_bars("AAPL", prior, end, Interval.MIN_5)
        wider_bars = {b["date"]: b for b in wider["bars"]}
        assert wider_bars[prior]["close"] == pytest.approx(98.0)

    async def test_a_dividend_inside_the_window_adjusts_the_earlier_bars(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        actions_store: CorporateActionsStore,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=10)
        end = TODAY - timedelta(days=4)
        sessions = calendar.sessions_in_range(start, end)
        prior, ex_date = sessions[-2], sessions[-1]

        def fetch(
            ticker: str, interval: Interval, first: date, last: date
        ) -> list[dict[str, Any]]:
            bars: list[dict[str, Any]] = []
            for session in calendar.sessions_in_range(first, last):
                if session == prior:
                    # Only the session's *last* bar is the prior close.
                    bars.extend(
                        _session_bars(
                            calendar,
                            session,
                            interval,
                            base_close=500.0,
                            last_close=100.0,
                        )
                    )
                else:
                    bars.extend(
                        _session_bars(calendar, session, interval)
                    )
            return bars

        intraday_polygon.fetch_intraday_bars = AsyncMock(side_effect=fetch)
        actions_store.upsert("AAPL", [_dividend(ex_date, 2.0)])

        result = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        bars = {b["date"]: b for b in result["bars"]}
        # 100 * (1 - 2/100) — the prior session's *last* bar is the close.
        assert bars[prior]["close"] == pytest.approx(98.0)
        # The ex-date is already in the new basis.
        assert bars[ex_date]["close"] == pytest.approx(100.0)

    async def test_a_split_rebases_the_earlier_bars(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
        actions_store: CorporateActionsStore,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=10)
        end = TODAY - timedelta(days=4)
        sessions = calendar.sessions_in_range(start, end)
        split_at = sessions[-1]

        actions_store.upsert("AAPL", [_split(split_at, 1.0, 2.0)])

        result = await service.get_bars("AAPL", start, end, Interval.MIN_5)

        bars = {b["date"]: b for b in result["bars"]}
        for session in sessions:
            if session < split_at:
                assert bars[session]["close"] == pytest.approx(50.0)
                assert bars[session]["volume"] == pytest.approx(2000.0)
        assert bars[split_at]["close"] == pytest.approx(100.0)

    async def test_unadjusted_skips_actions(
        self,
        service: IntradayBarsService,
        actions_store: CorporateActionsStore,
        calendar: MarketCalendar,
    ):
        start = TODAY - timedelta(days=10)
        end = TODAY - timedelta(days=4)
        sessions = calendar.sessions_in_range(start, end)

        actions_store.upsert("AAPL", [_split(sessions[-1], 1.0, 2.0)])

        result = await service.get_bars(
            "AAPL", start, end, Interval.MIN_5, adjusted=False
        )

        bars = {b["date"]: b for b in result["bars"]}
        for session in sessions:
            assert bars[session]["close"] == pytest.approx(100.0)
            assert bars[session]["volume"] == pytest.approx(1000.0)


class TestBatch:
    async def test_results_cover_every_symbol(
        self, service: IntradayBarsService
    ):
        start = TODAY - timedelta(days=4)
        end = TODAY - timedelta(days=1)

        outcome = await service.get_bars_batch(
            ["AAPL", "MSFT"], start, end, Interval.MIN_5
        )

        assert [r["ticker"] for r in outcome["results"]] == ["AAPL", "MSFT"]
        assert outcome["errors"] == []

    async def test_a_failing_symbol_does_not_fail_the_batch(
        self,
        service: IntradayBarsService,
        intraday_polygon: MagicMock,
    ):
        start = TODAY - timedelta(days=4)
        end = TODAY - timedelta(days=1)

        def fetch(
            ticker: str, interval: Interval, first: date, last: date
        ) -> list[dict[str, Any]]:
            if ticker == "MSFT":
                raise PolygonError(f"Polygon HTTP 429 for {ticker}")
            return []

        intraday_polygon.fetch_intraday_bars = AsyncMock(side_effect=fetch)

        outcome = await service.get_bars_batch(
            ["AAPL", "MSFT"], start, end, Interval.MIN_5
        )

        assert [r["ticker"] for r in outcome["results"]] == ["AAPL"]
        assert len(outcome["errors"]) == 1
        assert outcome["errors"][0]["ticker"] == "MSFT"
        assert isinstance(outcome["errors"][0]["error"], PolygonError)
