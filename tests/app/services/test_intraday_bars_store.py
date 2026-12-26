"""Tests for the per-ticker-per-interval-per-month IntradayBarsStore."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.config.settings import NY_TZ
from app.services.intervals import Interval
from app.services.intraday_bars_store import IntradayBarsStore


def _bar(timestamp: int, close: float = 100.5) -> dict:
    return {
        "t": timestamp,
        "o": 100.0,
        "h": 101.0,
        "l": 99.0,
        "c": close,
        "v": 1000.0,
        "vw": 100.2,
        "n": 10,
    }


def _ts_for_ny(d: date, hour: int = 10) -> int:
    """Epoch-ms for an ET timestamp on ``d``."""
    return int(
        datetime(d.year, d.month, d.day, hour, tzinfo=NY_TZ)
        .astimezone(UTC)
        .timestamp()
        * 1000
    )


@pytest.fixture
def store(tmp_path: Path) -> IntradayBarsStore:
    return IntradayBarsStore(tmp_path / "market_intraday")


class TestLayout:
    @pytest.mark.parametrize("bad", ["..", "../etc", "AA/BB", "AAPL.."])
    def test_path_for_rejects_traversal(
        self, store: IntradayBarsStore, bad: str
    ):
        with pytest.raises(ValueError, match="invalid ticker"):
            store.path_for(bad, Interval.MIN_5, "2024-06")

    def test_path_for(self, store: IntradayBarsStore):
        p = store.path_for("aapl", Interval.MIN_5, "2024-06")
        assert p.name == "2024-06.parquet"
        assert p.parent.name == "5m"
        assert p.parent.parent.name == "AAPL"

    def test_list_months_empty(self, store: IntradayBarsStore):
        assert store.list_months("AAPL", Interval.MIN_1) == []

    def test_list_months_after_write(self, store: IntradayBarsStore):
        store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(_ts_for_ny(date(2024, 6, 3)))]
        )
        store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(_ts_for_ny(date(2024, 5, 3)))]
        )
        store.write_bars(
            "AAPL", Interval.MIN_5, [_bar(_ts_for_ny(date(2024, 4, 3)))]
        )
        assert store.list_months("AAPL", Interval.MIN_1) == ["2024-05", "2024-06"]
        assert store.list_months("AAPL", Interval.MIN_5) == ["2024-04"]
        assert store.list_months("MSFT", Interval.MIN_1) == []


class TestWriteRead:
    def test_round_trip(self, store: IntradayBarsStore):
        ts = _ts_for_ny(date(2024, 6, 3))
        store.write_bars("AAPL", Interval.MIN_1, [_bar(ts)])

        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 3), date(2024, 6, 3)
        )
        assert len(result) == 1
        row = result[0]
        assert row["date"] == date(2024, 6, 3)
        assert row["ticker"] == "AAPL"
        assert row["bar_start"] == ts
        assert row["timestamp"] == ts + 60_000
        assert row["open"] == 100.0
        assert row["high"] == 101.0
        assert row["low"] == 99.0
        assert row["close"] == 100.5
        assert row["volume"] == 1000.0
        assert row["vwap"] == 100.2
        assert row["trade_count"] == 10

    def test_timestamp_is_the_bar_close(self, store: IntradayBarsStore):
        ts = _ts_for_ny(date(2024, 6, 3))
        store.write_bars("AAPL", Interval.MIN_5, [_bar(ts)])
        row = store.read_range(
            "AAPL", Interval.MIN_5, date(2024, 6, 3), date(2024, 6, 3)
        )[0]
        assert row["timestamp"] == ts + 5 * 60_000

    def test_missing_vwap_and_trade_count_are_none(
        self, store: IntradayBarsStore
    ):
        bar = _bar(_ts_for_ny(date(2024, 6, 3)))
        bar.pop("vw")
        bar.pop("n")
        store.write_bars("AAPL", Interval.MIN_1, [bar])

        row = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 3), date(2024, 6, 3)
        )[0]
        assert row["vwap"] is None
        assert row["trade_count"] is None

    def test_missing_months_contribute_nothing(self, store: IntradayBarsStore):
        store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(_ts_for_ny(date(2024, 6, 3)))]
        )
        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 1, 1), date(2024, 12, 31)
        )
        assert len(result) == 1

    def test_read_range_filters_by_session_date(self, store: IntradayBarsStore):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 6, 3))),
            _bar(_ts_for_ny(date(2024, 6, 5))),
        ])

        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 4), date(2024, 6, 6)
        )
        assert [row["date"] for row in result] == [date(2024, 6, 5)]

    def test_rows_are_sorted_by_bar_start(self, store: IntradayBarsStore):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 6, 5))),
            _bar(_ts_for_ny(date(2024, 6, 3))),
        ])
        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 1), date(2024, 6, 30)
        )
        starts = [row["bar_start"] for row in result]
        assert starts == sorted(starts)


class TestDedupe:
    def test_duplicate_bar_start_in_one_write_keeps_the_last(
        self, store: IntradayBarsStore
    ):
        ts = _ts_for_ny(date(2024, 6, 3))
        store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(ts, close=100.0), _bar(ts, close=200.0)]
        )

        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 3), date(2024, 6, 3)
        )
        assert len(result) == 1
        assert result[0]["close"] == 200.0

    def test_second_write_replaces_the_bar(self, store: IntradayBarsStore):
        ts = _ts_for_ny(date(2024, 6, 3))
        store.write_bars("AAPL", Interval.MIN_1, [_bar(ts, close=100.0)])
        store.write_bars("AAPL", Interval.MIN_1, [_bar(ts, close=200.0)])

        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 3), date(2024, 6, 3)
        )
        assert len(result) == 1
        assert result[0]["close"] == 200.0

    def test_new_count_is_zero_for_a_refetch(self, store: IntradayBarsStore):
        ts = _ts_for_ny(date(2024, 6, 3))
        assert store.write_bars("AAPL", Interval.MIN_1, [_bar(ts)]) == 1
        assert store.write_bars("AAPL", Interval.MIN_1, [_bar(ts)]) == 0

    def test_new_count_ignores_duplicates_within_one_write(
        self, store: IntradayBarsStore
    ):
        ts = _ts_for_ny(date(2024, 6, 3))
        assert store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(ts), _bar(ts)]
        ) == 1

    def test_new_count_counts_only_the_missing_bars(
        self, store: IntradayBarsStore
    ):
        first = _ts_for_ny(date(2024, 6, 3))
        second = _ts_for_ny(date(2024, 6, 4))
        store.write_bars("AAPL", Interval.MIN_1, [_bar(first)])
        assert store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(first), _bar(second)]
        ) == 1


class TestMonthPartitioning:
    def test_year_boundary_lands_in_two_files(self, store: IntradayBarsStore):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 12, 30))),
            _bar(_ts_for_ny(date(2025, 1, 2))),
        ])

        assert store.list_months("AAPL", Interval.MIN_1) == [
            "2024-12",
            "2025-01",
        ]

        result = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 12, 1), date(2025, 1, 31)
        )
        assert len(result) == 2

    def test_bars_are_partitioned_by_their_own_month(
        self, store: IntradayBarsStore
    ):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 6, 3))),
            _bar(_ts_for_ny(date(2024, 7, 3))),
        ])

        assert store.path_for("AAPL", Interval.MIN_1, "2024-06").exists()
        assert store.path_for("AAPL", Interval.MIN_1, "2024-07").exists()
        assert not store.path_for("AAPL", Interval.MIN_1, "2024-08").exists()


class TestCachedSessions:
    def test_returns_the_dates_that_have_bars(self, store: IntradayBarsStore):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 6, 3))),
            _bar(_ts_for_ny(date(2024, 6, 5))),
        ])

        assert store.cached_sessions(
            "AAPL", Interval.MIN_1, date(2024, 6, 1), date(2024, 6, 30)
        ) == [date(2024, 6, 3), date(2024, 6, 5)]

    def test_excludes_dates_outside_the_range(
        self, store: IntradayBarsStore
    ):
        store.write_bars("AAPL", Interval.MIN_1, [
            _bar(_ts_for_ny(date(2024, 5, 31))),
            _bar(_ts_for_ny(date(2024, 6, 3))),
        ])

        assert store.cached_sessions(
            "AAPL", Interval.MIN_1, date(2024, 6, 1), date(2024, 6, 30)
        ) == [date(2024, 6, 3)]

    def test_empty_for_unknown_ticker(self, store: IntradayBarsStore):
        assert store.cached_sessions(
            "NOPE", Interval.MIN_1, date(2024, 6, 1), date(2024, 6, 30)
        ) == []


class TestDeleteTicker:
    def test_returns_zero_for_unknown_ticker(self, store: IntradayBarsStore):
        assert store.delete_ticker("AAPL") == 0

    def test_deletes_every_interval(self, store: IntradayBarsStore):
        store.write_bars(
            "AAPL", Interval.MIN_1, [_bar(_ts_for_ny(date(2024, 6, 3)))]
        )
        store.write_bars(
            "AAPL", Interval.MIN_5, [_bar(_ts_for_ny(date(2024, 6, 3)))]
        )
        store.write_bars(
            "MSFT", Interval.MIN_1, [_bar(_ts_for_ny(date(2024, 6, 3)))]
        )

        assert store.delete_ticker("AAPL") == 2
        assert store.list_months("AAPL", Interval.MIN_1) == []
        assert store.list_months("AAPL", Interval.MIN_5) == []
        assert store.list_months("MSFT", Interval.MIN_1) == ["2024-06"]


class TestConcurrentWrites:
    """Two writers of one file must not lose each other's bars."""

    def test_concurrent_writes_of_one_month_keep_every_bar(
        self, tmp_path: Path
    ):
        store = IntradayBarsStore(tmp_path / "market_intraday")
        other = IntradayBarsStore(tmp_path / "market_intraday")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    store.write_bars,
                    "AAPL",
                    Interval.MIN_1,
                    [_bar(_ts_for_ny(date(2024, 6, 3)))],
                ),
                pool.submit(
                    other.write_bars,
                    "AAPL",
                    Interval.MIN_1,
                    [_bar(_ts_for_ny(date(2024, 6, 5)))],
                ),
            ]
            for future in futures:
                future.result()

        stored = store.read_range(
            "AAPL", Interval.MIN_1, date(2024, 6, 1), date(2024, 6, 30)
        )
        assert {row["date"] for row in stored} == {
            date(2024, 6, 3),
            date(2024, 6, 5),
        }
