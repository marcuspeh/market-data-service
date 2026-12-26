"""Tests for MarketDataService orchestration against real parquet stores."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, get_type_hints
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.clients.longbridge import LongbridgeError
from app.clients.polygon import PolygonError
from app.config.settings import NY_TZ, Settings
from app.services.corporate_actions_store import CorporateActionsStore
from app.services.market_bars_store import MarketBarsStore
from app.services.market_data_service import LOOKBACK, MarketDataService
from tests.conftest import FakeSettings


def _polygon_bar(timestamp: int) -> dict[str, Any]:
    """Raw Polygon.io bar shape (uses 't', 'o', etc.)."""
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


def _longbridge_bar(timestamp: int) -> dict[str, Any]:
    return _polygon_bar(timestamp)


def _bar(d: date, close: float = 100.0, volume: float = 1000.0) -> dict[str, Any]:
    """A Polygon-shaped bar dated ``d`` with a chosen close/volume."""
    bar = _polygon_bar(_ts_for_ny(d))
    bar["c"] = close
    bar["v"] = volume
    return bar


def _ts_for_ny(date_: date) -> int:
    """Epoch-ms whose NY date is ``date_`` (23:30 ET keeps CI TZ honest)."""
    return int(
        datetime(date_.year, date_.month, date_.day, 23, 30, tzinfo=NY_TZ)
        .astimezone(timezone.utc)
        .timestamp()
        * 1000
    )


def _split(d: date, split_from: float, split_to: float) -> dict[str, Any]:
    return {
        "date": d,
        "kind": "split",
        "split_from": split_from,
        "split_to": split_to,
        "cash_amount": None,
    }


def _dividend(d: date, cash: float) -> dict[str, Any]:
    return {
        "date": d,
        "kind": "dividend",
        "split_from": None,
        "split_to": None,
        "cash_amount": cash,
    }


@pytest.fixture
def store(tmp_path: Path) -> MarketBarsStore:
    return MarketBarsStore(tmp_path / "market")


@pytest.fixture
def actions_store(tmp_path: Path) -> CorporateActionsStore:
    return CorporateActionsStore(tmp_path / "corporate_actions")


@pytest.fixture
def service(
    fake_settings: FakeSettings,
    store: MarketBarsStore,
    actions_store: CorporateActionsStore,
) -> MarketDataService:
    polygon = MagicMock()
    longbridge = MagicMock()
    polygon.fetch_daily_bars = AsyncMock(return_value=[])
    polygon.fetch_splits = AsyncMock(return_value=[])
    polygon.fetch_dividends = AsyncMock(return_value=[])
    longbridge.fetch_today_bar = AsyncMock(return_value=None)
    return MarketDataService(
        fake_settings,
        store=store,
        actions_store=actions_store,
        polygon=polygon,
        longbridge=longbridge,
    )


@pytest.fixture
def today() -> date:
    return Settings.now_ny_date()


class TestShutdown:
    async def test_aclose_closes_both_upstream_clients(
        self, service: MarketDataService
    ):
        service._polygon = MagicMock()
        service._longbridge = MagicMock()
        service._polygon.aclose = AsyncMock()
        service._longbridge.aclose = AsyncMock()

        await service.aclose()

        service._polygon.aclose.assert_awaited_once()
        service._longbridge.aclose.assert_awaited_once()


class TestValidation:
    async def test_to_before_from_raises(self, service: MarketDataService):
        with pytest.raises(ValueError, match="after 'from'"):
            await service.get_bars("AAPL", date(2026, 1, 5), date(2026, 1, 1))

    async def test_ticker_is_uppercased(
        self, service: MarketDataService, today: date
    ):
        result = await service.get_bars("aapl", today, today)
        assert result["ticker"] == "AAPL"
        # No historical range because start == today.
        service._polygon.fetch_daily_bars.assert_not_called()


class TestHistoricalOnly:
    async def test_no_bar_backfill_when_cache_is_full(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)

        # The cache must cover the request *and* the dividend lookback.
        cache_start = start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )

        result = await service.get_bars("AAPL", start, end)
        service._polygon.fetch_daily_bars.assert_not_called()
        assert all(b["source"] == "cache" for b in result["bars"])
        assert result["backfilled_bars"] == 0

    async def test_actions_are_refreshed_even_when_the_cache_is_warm(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A split can be declared at any time, so a warm cache still syncs."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        cache_start = start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )
        service._polygon.fetch_splits = AsyncMock(
            return_value=[
                {
                    "execution_date": (start + timedelta(days=1)).isoformat(),
                    "split_from": 1.0,
                    "split_to": 2.0,
                }
            ]
        )

        await service.get_bars("AAPL", start, end)

        service._polygon.fetch_splits.assert_called_once()
        stored = service._actions.read("AAPL", start, end)
        assert len(stored) == 1
        assert stored[0]["kind"] == "split"

    async def test_action_sync_failure_does_not_fail_a_cached_read(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A Polygon outage on the actions endpoint must not fail a read.

        The bars are cached either way, so they are served with the
        actions already on disk instead of the request failing.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        cache_start = start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )
        service._polygon.fetch_splits = AsyncMock(
            side_effect=PolygonError("Polygon HTTP 429 for AAPL")
        )

        result = await service.get_bars("AAPL", start, end)

        assert result["bars"], "the cached bars must still be served"
        assert all(b["source"] == "cache" for b in result["bars"])

    async def test_failed_action_sync_is_not_remembered_as_fresh(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A failed sync must not be cached as fresh — the next read retries."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        cache_start = start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )
        service._polygon.fetch_splits = AsyncMock(
            side_effect=PolygonError("Polygon HTTP 429 for AAPL")
        )

        await service.get_bars("AAPL", start, end)
        service._polygon.fetch_splits.reset_mock()
        await service.get_bars("AAPL", start, end)

        service._polygon.fetch_splits.assert_called_once()

    async def test_action_sync_is_throttled_within_the_ttl(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A burst of reads must not become a burst of upstream calls."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        cache_start = start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )

        await service.get_bars("AAPL", start, end)
        await service.get_bars("AAPL", start, end)

        assert service._polygon.fetch_splits.call_count == 1

    async def test_action_sync_runs_again_for_a_different_era(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A sync for one era does not cover another era's records."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=60)
        sessions = service._calendar.sessions_in_range(start, end)

        # Two eras: a long hole between two spans.
        store.write_bars("AAPL", [_bar(d) for d in sessions[:2]])
        store.write_bars("AAPL", [_bar(d) for d in sessions[-2:]])
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        await service.get_bars("AAPL", start, sessions[1])
        await service.get_bars("AAPL", start, end)

        assert service._polygon.fetch_splits.call_count == 2

    async def test_action_sync_window_is_the_era_not_the_request(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """One sync covers every request for the same era.

        The window is the era's own history up to today, so a narrow
        request syncs what a wide one would — and the two share the sync
        instead of fetching the same records twice.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        wide_start = end - timedelta(days=60)

        cache_start = wide_start - LOOKBACK
        store.write_bars(
            "AAPL",
            [
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ],
        )

        await service.get_bars("AAPL", start, end)
        await service.get_bars("AAPL", wide_start, end)

        assert service._polygon.fetch_splits.call_count == 1

    async def test_backfills_from_polygon_for_missing_dates(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=5)

        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[
                _bar(end - timedelta(days=i)) for i in range(6)
            ]
        )

        result = await service.get_bars("AAPL", start, end)

        service._polygon.fetch_daily_bars.assert_called_once()
        assert result["backfilled_bars"] == 6
        cached = store.read_range("AAPL", start, end)
        assert len(cached) == 6

    async def test_asks_polygon_for_the_dividend_lookback(
        self, service: MarketDataService, today: date
    ):
        """An empty cache triggers one fetch covering lookback + window."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)

        await service.get_bars("AAPL", start, end)

        args = service._polygon.fetch_daily_bars.call_args.args
        assert args == ("AAPL", start - LOOKBACK, end)


class TestBackfillWindow:
    def test_none_extent_covers_request(self, service: MarketDataService):
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        assert service._backfill_window(start, end, None) == (start, end)

    def test_fully_cached_window_needs_no_fetch(self, service: MarketDataService):
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        extent = (date(2024, 12, 1), date(2025, 4, 1))
        assert service._backfill_window(start, end, extent) is None

    def test_extends_left_only(self, service: MarketDataService):
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        extent = (date(2025, 1, 15), date(2025, 4, 1))
        assert service._backfill_window(start, end, extent) == (
            start,
            date(2025, 1, 14),
        )

    def test_extends_right_only(self, service: MarketDataService):
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        extent = (date(2024, 12, 1), date(2025, 2, 1))
        assert service._backfill_window(start, end, extent) == (
            date(2025, 2, 2),
            end,
        )

    def test_extends_both_when_cache_is_interior(self, service: MarketDataService):
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        extent = (date(2025, 1, 20), date(2025, 2, 1))
        assert service._backfill_window(start, end, extent) == (start, end)

    def test_interior_holes_are_not_refetched(self, service: MarketDataService):
        """A gap inside the cached extent is a non-trading day, not a hole."""
        start, end = date(2025, 1, 1), date(2025, 3, 1)
        extent = (start, end)
        assert service._backfill_window(start, end, extent) is None

    def test_edges_without_a_session_are_not_refetched(
        self, service: MarketDataService
    ):
        """A request that ends on a weekend reaches no session past the cache.

        The cached bars already cover every session the request reaches,
        so nothing is missing even though the request's raw dates reach
        past the cache's edges.
        """
        # 2025-01-04 is a Saturday and 2025-02-01 is a Saturday; the
        # cached extent runs from the Monday after to the Friday before.
        start, end = date(2025, 1, 4), date(2025, 2, 1)
        extent = (date(2025, 1, 6), date(2025, 1, 31))
        assert service._backfill_window(start, end, extent) is None


class TestInteriorGaps:
    """A hole between two disjoint cached spans must not stay permanent."""

    async def test_single_missing_session_is_refetched(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """One missing trading day is a hole, not a closure.

        The calendar knows the exchange held a session on that date, so
        a cache that skips it is missing data — however short the gap
        around it is.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        cache_start = start - LOOKBACK

        sessions = service._calendar.sessions_in_range(cache_start, end)
        in_window = [d for d in sessions if start <= d <= end]
        assert len(in_window) >= 5
        hole = in_window[len(in_window) // 2]

        store.write_bars(
            "AAPL", [_bar(d) for d in sessions if d != hole]
        )
        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[_bar(d) for d in sessions]
        )

        result = await service.get_bars("AAPL", start, end)

        dates = [b["date"] for b in result["bars"]]
        assert hole in dates, "the missing trading day was never refetched"

    async def test_market_holiday_is_not_treated_as_a_hole(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A weekday the exchange did not trade is a closure, not a hole.

        A real cache holds the sessions and nothing else, so the
        holidays inside the window leave gaps. Those gaps are not
        missing data and must not trigger a whole-range refetch.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=60)
        cache_start = start - LOOKBACK

        sessions = service._calendar.sessions_in_range(cache_start, end)
        assert any(
            (b - a).days > 2 for a, b in zip(sessions, sessions[1:])
        ), "the test window must contain a market closure"

        store.write_bars("AAPL", [_bar(d) for d in sessions])
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        result = await service.get_bars("AAPL", start, end)

        for call in service._polygon.fetch_daily_bars.call_args_list:
            fetched_start, fetched_end = call.args[1:]
            assert not (
                fetched_start <= cache_start and fetched_end >= end
            ), "a holiday closure must not trigger a whole-range refetch"

        returned = {b["date"] for b in result["bars"]}
        assert {d for d in sessions if start <= d <= end} <= returned

    async def test_disjoint_cached_spans_are_refetched(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        cache_start = start - LOOKBACK

        # Two spans with a long hole between them.
        store.write_bars("AAPL", [_bar(cache_start), _bar(cache_start + timedelta(days=2))])
        store.write_bars("AAPL", [_bar(end - timedelta(days=2)), _bar(end)])

        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[
                _bar(cache_start + timedelta(days=i))
                for i in range((end - cache_start).days + 1)
            ]
        )

        result = await service.get_bars("AAPL", start, end)

        assert result["backfilled_bars"] > 0
        # Each hole is repaired with a fetch of that hole's own span, not
        # with a refetch of the whole range.
        for call in service._polygon.fetch_daily_bars.call_args_list:
            fetched_start, fetched_end = call.args[1:]
            assert not (
                fetched_start <= cache_start and fetched_end >= end
            ), "a hole must be repaired with a narrow fetch"
        # The hole is filled: bars now span the whole requested window.
        dates = [b["date"] for b in result["bars"]]
        assert len(dates) == (end - start).days + 1

    async def test_weekend_gap_is_not_treated_as_a_hole(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A normal weekend is a closure, not missing data."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        cache_start = start - LOOKBACK

        # Consecutive trading days only (weekends skipped).
        trading = []
        trading_dates = set()
        d = cache_start
        while d <= end:
            if d.weekday() < 5:
                trading.append(_bar(d))
                trading_dates.add(d)
            d += timedelta(days=1)
        store.write_bars("AAPL", trading)

        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        result = await service.get_bars("AAPL", start, end)

        # A weekend gap must never trigger a whole-range refetch — that
        # is the signature of the interior-hole path. The edge logic may
        # still ask for the non-trading days *before* the first cached
        # bar (when the lookback start lands on a weekend), or for the
        # ones *after* the last cached bar (when the window ends on a
        # weekend), so the assertion is that no fetch spans the whole
        # covered range.
        for call in service._polygon.fetch_daily_bars.call_args_list:
            fetched_start, fetched_end = call.args[1:]
            spans_covered_range = (
                fetched_start <= cache_start and fetched_end >= end
            )
            assert not spans_covered_range, (
                "a weekend gap must not trigger a whole-range refetch"
            )

        # No trading day was lost.
        returned = {b["date"] for b in result["bars"]}
        assert {d for d in trading_dates if start <= d <= end} <= returned

    async def test_hole_is_refetched_even_when_the_request_extends_past_the_cache(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """The gap check must not be skipped by the edge-extension logic.

        When the request reaches past either end of the cache, the edge
        logic has a window to fetch — but the hole between the two spans
        still has to be looked at on its own.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=40)

        # Two spans with a hole between them, and a request that starts
        # before the cache and ends after it.
        store.write_bars("AAPL", [_bar(start), _bar(start + timedelta(days=3))])
        store.write_bars("AAPL", [_bar(end - timedelta(days=3)), _bar(end)])

        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        await service.get_bars("AAPL", start, end)

        fetched = [
            call.args[1:] for call in service._polygon.fetch_daily_bars.call_args_list
        ]
        assert any(
            first <= start + timedelta(days=4) and last >= end - timedelta(days=4)
            for first, last in fetched
        ), "the hole between the two spans was never fetched"

    async def test_a_hole_outside_the_requested_window_is_never_whole_range_refetched(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A hole the request doesn't reach into is still checked.

        The era structure has to be known whatever the request covers —
        it is what anchors the adjustment — so the hole is confirmed with
        the upstream. It is confirmed with a narrow fetch, never with a
        refetch of the whole range.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=40)

        store.write_bars("AAPL", [_bar(start), _bar(start + timedelta(days=3))])
        store.write_bars("AAPL", [_bar(end - timedelta(days=3)), _bar(end)])

        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        # Request only the first span — the hole is out of range.
        await service.get_bars("AAPL", start, start + timedelta(days=3))

        for call in service._polygon.fetch_daily_bars.call_args_list:
            fetched_start, fetched_end = call.args[1:]
            assert not (
                fetched_start <= start - LOOKBACK and fetched_end >= end
            ), "a hole must never trigger a whole-range refetch"

    async def test_a_failed_upstream_check_is_asked_again_on_the_next_request(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A hole the upstream could not be asked about stays unknown.

        The check failed, so the hole is *not* confirmed empty. Caching it
        as confirmed would keep the next request from asking the upstream
        again, and the missing bar would stay missing for the length of
        the TTL.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        cache_start = start - LOOKBACK

        sessions = service._calendar.sessions_in_range(cache_start, end)
        in_window = [d for d in sessions if start <= d <= end]
        hole = in_window[len(in_window) // 2]

        store.write_bars("AAPL", [_bar(d) for d in sessions if d != hole])

        checks: list[tuple[date, date]] = []

        def fetch(ticker: str, first: date, last: date) -> list[dict[str, Any]]:
            if first == last == hole:
                checks.append((first, last))
                raise PolygonError("upstream is down")
            return []

        service._polygon.fetch_daily_bars = AsyncMock(side_effect=fetch)

        await service.get_bars("AAPL", start, end)
        assert len(checks) == 1, "the hole was never checked"

        await service.get_bars("AAPL", start, end)
        assert len(checks) == 2, (
            "the failed check was cached as a confirmed hole, so the "
            "upstream was not asked again"
        )


class TestToday:
    async def test_longbridge_called_when_end_includes_today(
        self, service: MarketDataService, today: date
    ):
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )
        result = await service.get_bars("AAPL", today, today)
        service._longbridge.fetch_today_bar.assert_called_once_with("AAPL")
        longbridge_bars = [b for b in result["bars"] if b["source"] == "longbridge"]
        assert len(longbridge_bars) == 1

    async def test_longbridge_bar_is_never_persisted_to_parquet(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """Today's Longbridge bar stays in the response only — never in parquet."""
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )

        result = await service.get_bars("AAPL", today, today)

        assert any(b["source"] == "longbridge" for b in result["bars"])
        cached = store.read_range("AAPL", today, today)
        assert cached == []
        assert list(store.list_years("AAPL")) == []

    async def test_no_longbridge_call_when_end_is_yesterday(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        end = today - timedelta(days=1)
        store.write_bars("AAPL", [_polygon_bar(_ts_for_ny(end))])
        result = await service.get_bars("AAPL", end, end)
        service._longbridge.fetch_today_bar.assert_not_called()
        assert all(b["source"] == "cache" for b in result["bars"])

    async def test_longbridge_none_result_is_silently_skipped(
        self, service: MarketDataService, today: date
    ):
        service._longbridge.fetch_today_bar = AsyncMock(return_value=None)
        result = await service.get_bars("AAPL", today, today)
        assert result["bars"] == []

    async def test_no_duplicate_dates_in_the_response(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """Each trading day appears exactly once in the response.

        A cached bar and the live bar must never land on the same date.
        """
        end = today - timedelta(days=1)
        store.write_bars("AAPL", [_bar(end)])

        # Longbridge's last completed candle is still yesterday's.
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(end))
        )

        result = await service.get_bars("AAPL", end, today)

        dates = [b["date"] for b in result["bars"]]
        assert len(dates) == len(set(dates))
        assert today not in dates

    async def test_bars_are_sorted_by_timestamp(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        end = today - timedelta(days=2)
        store.write_bars(
            "AAPL",
            [
                _polygon_bar(_ts_for_ny(end)),
                _polygon_bar(_ts_for_ny(end - timedelta(days=1))),
            ],
        )
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )

        result = await service.get_bars("AAPL", end - timedelta(days=1), today)
        timestamps = [b["timestamp"] for b in result["bars"]]
        assert timestamps == sorted(timestamps)

    async def test_cached_today_row_is_filtered_out(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A stale intraday row in parquet for today must be dropped."""
        store.write_bars("AAPL", [_polygon_bar(_ts_for_ny(today))])

        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )

        result = await service.get_bars("AAPL", today, today)

        assert len(result["bars"]) == 1
        assert result["bars"][0]["source"] == "longbridge"

    async def test_live_bar_is_served_when_the_window_starts_after_the_cache(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """A request that starts after the last cached bar still gets today.

        The cache ends before the request's window opens, so no era
        resolves for it and no cached bar is served. The live bar is the
        symbol's current issuer's, so it must not be dropped with them.
        """
        last_cached = today - timedelta(days=2)
        store.write_bars("AAPL", [_bar(last_cached)])
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )

        result = await service.get_bars(
            "AAPL", last_cached + timedelta(days=1), today
        )

        assert [b["date"] for b in result["bars"]] == [today]
        assert result["bars"][0]["source"] == "longbridge"


class TestErrorMapping:
    async def test_polygon_error_propagates(
        self, service: MarketDataService, today: date
    ):
        service._polygon.fetch_daily_bars = AsyncMock(
            side_effect=PolygonError("polygon boom")
        )
        with pytest.raises(PolygonError, match="polygon boom"):
            await service.get_bars(
                "AAPL",
                today - timedelta(days=3),
                today - timedelta(days=1),
            )

    async def test_longbridge_error_propagates(
        self, service: MarketDataService, today: date
    ):
        service._longbridge.fetch_today_bar = AsyncMock(
            side_effect=LongbridgeError("longbridge boom")
        )
        with pytest.raises(LongbridgeError, match="longbridge boom"):
            await service.get_bars("AAPL", today, today)


class TestPolygonBackfillGuards:
    async def test_today_bar_from_polygon_is_not_persisted(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """Polygon can return today's intraday bar — filter before persisting."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)

        polygon_bars = [
            _polygon_bar(_ts_for_ny(start + timedelta(days=i))) for i in range(5)
        ] + [_polygon_bar(_ts_for_ny(today))]

        service._polygon.fetch_daily_bars = AsyncMock(return_value=polygon_bars)
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_longbridge_bar(_ts_for_ny(today))
        )

        result = await service.get_bars("AAPL", start, today)

        assert result["backfilled_bars"] == 5
        cached = store.read_range("AAPL", start, today)
        assert len(cached) == 5
        cached_dates = {row["date"] for row in cached}
        assert today not in cached_dates
        assert any(b["source"] == "longbridge" for b in result["bars"])


class TestAdjustmentsOnRead:
    async def test_split_scales_bars_before_execution_date(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        store.write_bars(
            "AAPL", [_bar(start + timedelta(days=i), close=200.0) for i in range(5)]
        )
        actions_store.upsert("AAPL", [_split(start + timedelta(days=2), 1.0, 2.0)])

        result = await service.get_bars("AAPL", start, end)
        bars = {b["date"]: b for b in result["bars"]}

        # 2-for-1: everything before the execution date halves.
        assert bars[start]["close"] == pytest.approx(100.0)
        assert bars[start + timedelta(days=1)]["close"] == pytest.approx(100.0)
        assert bars[start]["volume"] == pytest.approx(2000.0)
        # The execution date itself is already in the new basis.
        assert bars[start + timedelta(days=2)]["close"] == pytest.approx(200.0)
        assert bars[start + timedelta(days=2)]["volume"] == pytest.approx(1000.0)

    async def test_dividend_scales_bars_before_ex_date(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        store.write_bars(
            "AAPL", [_bar(start + timedelta(days=i), close=100.0) for i in range(5)]
        )
        actions_store.upsert(
            "AAPL", [_dividend(start + timedelta(days=2), 2.0)]
        )

        result = await service.get_bars("AAPL", start, end)
        bars = {b["date"]: b for b in result["bars"]}

        # Prior close 100, cash 2 → factor 0.98 on everything before the ex-date.
        assert bars[start]["close"] == pytest.approx(98.0)
        assert bars[start + timedelta(days=1)]["close"] == pytest.approx(98.0)
        assert bars[start + timedelta(days=2)]["close"] == pytest.approx(100.0)
        # Cash dividends never touch volume.
        assert bars[start]["volume"] == pytest.approx(1000.0)

    async def test_split_and_dividend_compose_end_to_end(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """A dividend sized off a split-adjusted close, end to end."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        # Realistic split pricing: 200 before the split, 100 after.
        closes = [200.0, 200.0, 100.0, 100.0, 100.0]
        store.write_bars(
            "AAPL",
            [
                _bar(start + timedelta(days=i), close=closes[i])
                for i in range(5)
            ],
        )
        actions_store.upsert(
            "AAPL",
            [
                _split(start + timedelta(days=2), 1.0, 2.0),
                _dividend(start + timedelta(days=3), 2.0),
            ],
        )

        result = await service.get_bars("AAPL", start, end)
        bars = {b["date"]: b for b in result["bars"]}

        # The split rebases 200 → 100. The dividend is sized off the prior
        # close in that basis (100), so it takes 2% off every bar before
        # its own ex-date.
        assert bars[start]["close"] == pytest.approx(98.0)
        assert bars[start + timedelta(days=1)]["close"] == pytest.approx(98.0)
        assert bars[start + timedelta(days=2)]["close"] == pytest.approx(98.0)
        assert bars[start + timedelta(days=3)]["close"] == pytest.approx(100.0)
        # Volume only ever reflects the split.
        assert bars[start]["volume"] == pytest.approx(2000.0)
        assert bars[start + timedelta(days=2)]["volume"] == pytest.approx(1000.0)

    async def test_unadjusted_skips_actions(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        store.write_bars(
            "AAPL",
            [
                _bar(start + timedelta(days=i), close=200.0, volume=1000.0)
                for i in range(5)
            ],
        )
        actions_store.upsert(
            "AAPL",
            [
                _split(start + timedelta(days=2), 1.0, 2.0),
                _dividend(start + timedelta(days=3), 2.0),
            ],
        )

        result = await service.get_bars("AAPL", start, end, adjusted=False)
        bars = {b["date"]: b for b in result["bars"]}

        for bar_date in [start + timedelta(days=i) for i in range(5)]:
            assert bars[bar_date]["close"] == pytest.approx(200.0)
            assert bars[bar_date]["volume"] == pytest.approx(1000.0)

    async def test_raw_prices_are_stored_unadjusted(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        today: date,
    ):
        """The cache keeps vendor prices; only the response is adjusted."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=2)
        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[
                _bar(start + timedelta(days=i), close=200.0) for i in range(3)
            ]
        )
        service._polygon.fetch_splits = AsyncMock(
            return_value=[
                {
                    "execution_date": (start + timedelta(days=1)).isoformat(),
                    "split_from": 1.0,
                    "split_to": 2.0,
                }
            ]
        )

        result = await service.get_bars("AAPL", start, end)

        assert result["bars"][0]["close"] == pytest.approx(100.0)
        cached = store.read_range("AAPL", start, end)
        assert [row["close"] for row in cached] == [200.0, 200.0, 200.0]

    async def test_actions_are_persisted_during_backfill(
        self,
        service: MarketDataService,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        ex_date = start + timedelta(days=2)
        service._polygon.fetch_splits = AsyncMock(
            return_value=[
                {
                    "execution_date": ex_date.isoformat(),
                    "split_from": 1.0,
                    "split_to": 2.0,
                }
            ]
        )

        await service.get_bars("AAPL", start, end)

        stored = actions_store.read("AAPL", start, end)
        assert len(stored) == 1
        assert stored[0]["kind"] == "split"
        assert stored[0]["date"] == ex_date

    async def test_lookback_bars_are_not_returned(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        today: date,
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)
        store.write_bars(
            "AAPL",
            [_bar(start - timedelta(days=1))] + [_bar(start + timedelta(days=i)) for i in range(5)],
        )

        result = await service.get_bars("AAPL", start, end)

        dates = [b["date"] for b in result["bars"]]
        assert dates == [start + timedelta(days=i) for i in range(5)]


class TestBackfillYesterday:
    async def test_writes_yesterdays_bar_only(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        yesterday = today - timedelta(days=1)
        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[_polygon_bar(_ts_for_ny(yesterday))]
        )

        count = await service.backfill_yesterday("AAPL")
        assert count == 1

        cached = store.read_range("AAPL", yesterday, yesterday)
        assert len(cached) == 1

    async def test_returns_zero_when_polygon_returns_no_bar(
        self, service: MarketDataService
    ):
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])
        assert await service.backfill_yesterday("AAPL") == 0

    async def test_refreshes_recent_corporate_actions(
        self, service: MarketDataService, actions_store: CorporateActionsStore, today: date
    ):
        yesterday = today - timedelta(days=1)
        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[_polygon_bar(_ts_for_ny(yesterday))]
        )
        service._polygon.fetch_dividends = AsyncMock(
            return_value=[
                {
                    "ex_dividend_date": yesterday.isoformat(),
                    "cash_amount": 0.25,
                }
            ]
        )

        await service.backfill_yesterday("AAPL")

        stored = actions_store.read("AAPL", yesterday, today)
        assert len(stored) == 1
        assert stored[0]["kind"] == "dividend"
        assert stored[0]["cash_amount"] == pytest.approx(0.25)


class TestBatch:
    async def test_results_cover_every_symbol(
        self, service: MarketDataService, today: date
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)

        outcome = await service.get_bars_batch(["AAPL", "MSFT"], start, end)

        assert [r["ticker"] for r in outcome["results"]] == ["AAPL", "MSFT"]
        assert outcome["errors"] == []

    async def test_a_failing_symbol_does_not_fail_the_batch(
        self, service: MarketDataService, today: date
    ):
        end = today - timedelta(days=1)
        start = end - timedelta(days=4)

        def _fetch(ticker: str, start: date, end: date) -> list[dict[str, Any]]:
            if ticker == "MSFT":
                raise PolygonError(f"Polygon HTTP 429 for {ticker}")
            return []

        service._polygon.fetch_daily_bars = AsyncMock(side_effect=_fetch)

        outcome = await service.get_bars_batch(["AAPL", "MSFT"], start, end)

        assert [r["ticker"] for r in outcome["results"]] == ["AAPL"]
        assert len(outcome["errors"]) == 1
        assert outcome["errors"][0]["ticker"] == "MSFT"
        assert isinstance(outcome["errors"][0]["error"], PolygonError)


class TestShutdown:
    """Releasing the upstream client must never raise.

    The service's ``aclose`` runs during app shutdown. A failure there
    would abort the rest of the shutdown and strand the other HTTP
    connection pools.
    """

    async def test_aclose_survives_a_stubbed_polygon(
        self, service: MarketDataService
    ):
        # The stub's ``aclose`` is not awaitable, so awaiting it directly
        # would raise TypeError.
        await service.aclose()

    async def test_aclose_closes_the_polygon_client(
        self, service: MarketDataService
    ):
        service._polygon.aclose = AsyncMock()

        await service.aclose()

        service._polygon.aclose.assert_awaited_once()


class TestSymbolEras:
    """A symbol's history can cover two issuers; one is served at a time.

    A ticker symbol gets reused: the upstream keeps each issuer's history
    under the symbol it traded with. Serving both issuers' bars as one
    series makes the seam look like a market move that never happened.
    """

    async def test_a_boundary_splits_the_series_and_one_era_is_served(
        self, service: MarketDataService, store: MarketBarsStore, today: date
    ):
        """Upstream has no bars for the hole: the symbol changed hands."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=60)
        sessions = service._calendar.sessions_in_range(start, end)
        assert len(sessions) > 20

        # Two spans with a long hole between them, and nothing from the
        # upstream for the hole.
        store.write_bars("AAPL", [_bar(d) for d in sessions[:2]])
        store.write_bars("AAPL", [_bar(d) for d in sessions[-2:]])
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        result = await service.get_bars("AAPL", start, end)

        assert len(result["segments"]) == 2
        assert result["truncated"] is True
        assert result["served_segment"]["start"] == sessions[-2]
        # Only the later era's bars are served.
        assert {b["date"] for b in result["bars"]} == {
            sessions[-2],
            sessions[-1],
        }

    async def test_a_split_recorded_for_another_era_does_not_rebase_the_earlier_era(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """A split belongs to the issuer that recorded it.

        The symbol was taken over on the second span's first bar and the
        upstream records that as a split. It must not rebase the earlier
        issuer's prices — the two are different securities.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=60)
        sessions = service._calendar.sessions_in_range(start, end)

        store.write_bars(
            "AAPL", [_bar(d, close=100.0) for d in sessions[:3]]
        )
        store.write_bars(
            "AAPL", [_bar(d, close=50.0) for d in sessions[-3:]]
        )
        service._polygon.fetch_daily_bars = AsyncMock(return_value=[])

        # A 3-for-1 recorded on the first bar of the later era.
        actions_store.upsert("AAPL", [_split(sessions[-3], 3.0, 1.0)])

        # Ask for the earlier era: its prices are its own.
        earlier = await service.get_bars("AAPL", start, sessions[2])
        bars = {b["date"]: b for b in earlier["bars"]}

        assert earlier["served_segment"]["end"] == sessions[2]
        assert bars[sessions[0]]["close"] == pytest.approx(100.0)
        assert bars[sessions[0]]["volume"] == pytest.approx(1000.0)

        # And the later era's own split does not rebase its prices either:
        # it is recorded on the era's first bar, so nothing precedes it.
        later = await service.get_bars("AAPL", start, end)
        later_bars = {b["date"]: b for b in later["bars"]}
        assert later["served_segment"]["start"] == sessions[-3]
        assert later_bars[sessions[-1]]["close"] == pytest.approx(50.0)

    async def test_backfilled_bars_counts_only_new_history(
        self, service: MarketDataService, today: date
    ):
        """A second identical request must not re-report the same backfill."""
        end = today - timedelta(days=1)
        start = end - timedelta(days=5)
        service._polygon.fetch_daily_bars = AsyncMock(
            return_value=[
                _bar(start + timedelta(days=i)) for i in range(6)
            ]
        )

        first = await service.get_bars("AAPL", start, end)
        assert first["backfilled_bars"] == 6

        second = await service.get_bars("AAPL", start, end)
        assert second["backfilled_bars"] == 0


class TestSegmentAnnotations:
    """The gaps a segment is built from are the gaps the gaps helper makes.

    The two are separate methods, so their shapes have to agree for the
    unpack inside ``_segments`` to bind the right names.
    """

    def test_segments_annotates_the_gaps_the_gaps_helper_returns(self):
        produced = get_type_hints(MarketDataService._gaps)["return"]
        consumed = get_type_hints(MarketDataService._segments)["gaps"]
        assert consumed == produced


class TestAdjustmentBasis:
    """A bar's price is a function of the data, not of the request."""

    async def test_a_price_does_not_depend_on_the_window_end(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """The same date must return the same close whatever the window.

        A consumer that reads a symbol in chunks has to be able to stitch
        the chunks back together.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        sessions = service._calendar.sessions_in_range(start, end)

        store.write_bars(
            "AAPL", [_bar(d, close=100.0) for d in sessions]
        )
        # A dividend inside the era but outside the narrow window.
        actions_store.upsert("AAPL", [_dividend(sessions[4], 2.0)])

        narrow = await service.get_bars("AAPL", start, sessions[3])
        wide = await service.get_bars("AAPL", start, end)

        narrow_closes = {b["date"]: b["close"] for b in narrow["bars"]}
        wide_closes = {b["date"]: b["close"] for b in wide["bars"]}
        assert narrow_closes
        for bar_date, close in narrow_closes.items():
            assert wide_closes[bar_date] == pytest.approx(close), (
                f"{bar_date} changed with the window end"
            )

    async def test_a_dividend_is_sized_against_a_close_in_the_same_share_basis(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """A dividend that follows a split must remove the right drop.

        The stored cash is Polygon's ``split_adjusted_cash_amount``: the
        cash expressed in today's share basis. Sizing it against a close
        that has not been rebased for the split would remove the wrong
        drop, and the error would compound down the series.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        sessions = service._calendar.sessions_in_range(start, end)

        # 100 before a 4-for-1 split, 25 after it.
        split_at = sessions[10]
        store.write_bars(
            "AAPL",
            [_bar(d, close=100.0) for d in sessions if d < split_at]
            + [_bar(d, close=25.0) for d in sessions if d >= split_at],
        )
        # A $1.00 dividend paid before the split, stored in today's share
        # basis: 1.00 / 4 = 0.25.
        actions_store.upsert(
            "AAPL",
            [_dividend(sessions[5], 0.25), _split(split_at, 1.0, 4.0)],
        )

        # A window that ends before the split still has to price the
        # dividend correctly: the split is not a function of the request.
        result = await service.get_bars("AAPL", start, sessions[6])
        bars = {b["date"]: b for b in result["bars"]}

        # 100 * (1/4) * (1 - 1.00/100) = 24.75.
        assert bars[sessions[0]]["close"] == pytest.approx(24.75)
        # The split is the only thing that touches volume.
        assert bars[sessions[0]]["volume"] == pytest.approx(4000.0)

    async def test_a_split_dated_today_rebases_the_era_before_it(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """The active issuer's era runs to today, not to its last cached bar.

        The cache only holds bars up to the last completed session, so
        the era's last bar is yesterday. A split dated today belongs to
        that issuer and rebases the bars before it; the live bar is
        already post-split.
        """
        start = today - timedelta(days=60)
        sessions = service._calendar.sessions_in_range(start, today)
        assert sessions

        store.write_bars(
            "AAPL",
            [_bar(d, close=100.0) for d in sessions if d < today],
        )
        # A 2-for-1 dated today.
        actions_store.upsert("AAPL", [_split(today, 1.0, 2.0)])
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_bar(today, close=50.0)
        )

        result = await service.get_bars("AAPL", start, today)
        bars = {b["date"]: b for b in result["bars"]}

        for d in sessions:
            if d < today:
                assert bars[d]["close"] == pytest.approx(50.0)
                assert bars[d]["volume"] == pytest.approx(2000.0)
        # Today's bar is already post-split.
        assert bars[today]["close"] == pytest.approx(50.0)

    async def test_a_dividend_is_sized_in_the_share_basis_of_today(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        actions_store: CorporateActionsStore,
        today: date,
    ):
        """A split dated today does not put the era's cash in another basis.

        The cash of a dividend is stored in today's share basis. The era
        being served is today's issuer, so its prices are rebased into
        that same basis and the cash needs no conversion: the dividend
        must not be sized against a pre-split close.
        """
        start = today - timedelta(days=60)
        sessions = service._calendar.sessions_in_range(start, today)
        assert sessions

        store.write_bars(
            "AAPL",
            [_bar(d, close=100.0) for d in sessions if d < today],
        )
        # A $0.50 dividend paid before the split, stored in today's share
        # basis: 0.50 / 2 = 0.25.
        actions_store.upsert(
            "AAPL",
            [_dividend(sessions[5], 0.25), _split(today, 1.0, 2.0)],
        )
        service._longbridge.fetch_today_bar = AsyncMock(
            return_value=_bar(today, close=50.0)
        )

        result = await service.get_bars("AAPL", start, today)
        bars = {b["date"]: b for b in result["bars"]}

        # 100 * (1/2) * (1 - 0.25/50) = 49.75.
        assert bars[sessions[0]]["close"] == pytest.approx(49.75)
        # The ex-date bar itself keeps its post-split price.
        assert bars[sessions[5]]["close"] == pytest.approx(50.0)

    async def test_a_narrow_request_syncs_the_actions_a_wide_one_would(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        today: date,
    ):
        """The action sync must not be bounded by the request's window.

        The records on disk are what the adjustment is computed from, so
        a narrow request that synced only its own window would leave the
        store without a later action — and the same bar would then be
        priced differently than after a wide request.
        """
        end = today - timedelta(days=1)
        start = end - timedelta(days=30)
        sessions = service._calendar.sessions_in_range(start, end)

        store.write_bars(
            "AAPL", [_bar(d, close=100.0) for d in sessions]
        )
        # A split dated after the narrow window ends, before today.
        split_at = end + timedelta(days=1)

        def fetch_splits(
            ticker: str, first: date, last: date
        ) -> list[dict[str, Any]]:
            # The upstream filters by execution date, as Polygon does.
            if not first <= split_at <= last:
                return []
            return [
                {
                    "execution_date": split_at.isoformat(),
                    "split_from": 1.0,
                    "split_to": 2.0,
                }
            ]

        service._polygon.fetch_splits = AsyncMock(side_effect=fetch_splits)

        result = await service.get_bars("AAPL", start, end)

        synced_start, synced_end = service._polygon.fetch_splits.await_args.args[1:]
        assert synced_end == today, (
            "the action sync was bounded by the request's end, so the "
            "store is missing the actions a wider request would fetch"
        )
        assert synced_start == result["served_segment"]["start"] - LOOKBACK, (
            "the action sync was bounded by the request's start, so the "
            "store is missing the era's earlier records"
        )

    async def test_a_bar_is_priced_the_same_after_a_narrow_and_a_wide_request(
        self,
        service: MarketDataService,
        store: MarketBarsStore,
        today: date,
    ):
        """The records on disk must not depend on which request fetched them.

        A split dated after a narrow request's end still rebases the bars
        before it, so the narrow request must see it too — otherwise the
        same bar carries two prices depending on the request that ran.
        """
        narrow_end = today - timedelta(days=10)
        start = narrow_end - timedelta(days=30)
        cache_start = start - LOOKBACK
        sessions = service._calendar.sessions_in_range(cache_start, today)
        in_window = [d for d in sessions if start <= d <= narrow_end]

        store.write_bars(
            "AAPL", [_bar(d, close=100.0) for d in sessions]
        )
        # A 2-for-1 between the narrow window's end and today.
        split_at = narrow_end + timedelta(days=5)

        def fetch_splits(
            ticker: str, first: date, last: date
        ) -> list[dict[str, Any]]:
            # The upstream filters by execution date, as Polygon does.
            if not first <= split_at <= last:
                return []
            return [
                {
                    "execution_date": split_at.isoformat(),
                    "split_from": 1.0,
                    "split_to": 2.0,
                }
            ]

        service._polygon.fetch_splits = AsyncMock(side_effect=fetch_splits)

        narrow = await service.get_bars("AAPL", start, narrow_end)
        wide = await service.get_bars("AAPL", start, today)

        narrow_closes = {b["date"]: b["close"] for b in narrow["bars"]}
        wide_closes = {b["date"]: b["close"] for b in wide["bars"]}
        assert narrow_closes
        for bar_date, close in narrow_closes.items():
            assert wide_closes[bar_date] == pytest.approx(close), (
                f"{bar_date} was priced differently after a wider request"
            )
        # The split rebased the bars before it, in both requests.
        assert narrow_closes[in_window[0]] == pytest.approx(50.0)
