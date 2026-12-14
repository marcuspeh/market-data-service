"""Tests for the Interval enum and its bar-window helpers."""

from __future__ import annotations

import pytest

from app.services.intervals import Interval, bar_close_ms, session_bar_count

MINUTE_MS = 60_000
REGULAR_SESSION_MS = 390 * MINUTE_MS
EARLY_CLOSE_MS = 210 * MINUTE_MS


class TestValues:
    def test_members_and_values(self):
        assert [i.value for i in Interval] == ["1d", "1m", "5m", "15m", "30m"]
        assert Interval.DAY.value == "1d"
        assert Interval.MIN_1.value == "1m"
        assert Interval.MIN_5.value == "5m"
        assert Interval.MIN_15.value == "15m"
        assert Interval.MIN_30.value == "30m"

    @pytest.mark.parametrize(
        ("value", "member"),
        [
            ("1d", Interval.DAY),
            ("1m", Interval.MIN_1),
            ("5m", Interval.MIN_5),
            ("15m", Interval.MIN_15),
            ("30m", Interval.MIN_30),
        ],
    )
    def test_round_trips_as_a_plain_string(self, value: str, member: Interval):
        assert Interval(value) is member
        assert member == value
        assert isinstance(member, str)

    def test_str_is_the_wire_value(self):
        assert str(Interval.DAY) == "1d"
        assert str(Interval.MIN_5) == "5m"

    def test_unknown_value_is_rejected(self):
        with pytest.raises(ValueError):
            Interval("2m")


class TestPolygonMapping:
    @pytest.mark.parametrize(
        ("interval", "multiplier", "timespan"),
        [
            (Interval.DAY, 1, "day"),
            (Interval.MIN_1, 1, "minute"),
            (Interval.MIN_5, 5, "minute"),
            (Interval.MIN_15, 15, "minute"),
            (Interval.MIN_30, 30, "minute"),
        ],
    )
    def test_multiplier_and_timespan(
        self, interval: Interval, multiplier: int, timespan: str
    ):
        assert interval.polygon_multiplier == multiplier
        assert interval.polygon_timespan == timespan


class TestDurations:
    @pytest.mark.parametrize(
        ("interval", "duration_ms"),
        [
            (Interval.DAY, 86_400_000),
            (Interval.MIN_1, 60_000),
            (Interval.MIN_5, 300_000),
            (Interval.MIN_15, 900_000),
            (Interval.MIN_30, 1_800_000),
        ],
    )
    def test_duration_ms(self, interval: Interval, duration_ms: int):
        assert interval.duration_ms == duration_ms

    @pytest.mark.parametrize(
        ("interval", "is_intraday"),
        [
            (Interval.DAY, False),
            (Interval.MIN_1, True),
            (Interval.MIN_5, True),
            (Interval.MIN_15, True),
            (Interval.MIN_30, True),
        ],
    )
    def test_is_intraday(self, interval: Interval, is_intraday: bool):
        assert interval.is_intraday is is_intraday


class TestBarCloseMs:
    def test_returns_the_bar_end(self):
        start = 1_767_225_000_000
        assert bar_close_ms(start, Interval.MIN_5) == start + 300_000
        assert bar_close_ms(start, Interval.MIN_1) == start + 60_000
        assert bar_close_ms(start, Interval.MIN_15) == start + 900_000
        assert bar_close_ms(start, Interval.MIN_30) == start + 1_800_000

    def test_daily_bar_closes_at_the_next_midnight(self):
        start = 1_767_225_000_000
        assert bar_close_ms(start, Interval.DAY) == start + 86_400_000


class TestSessionBarCount:
    @pytest.mark.parametrize(
        ("interval", "count"),
        [
            (Interval.MIN_1, 390),
            (Interval.MIN_5, 78),
            (Interval.MIN_15, 26),
            (Interval.MIN_30, 13),
        ],
    )
    def test_regular_session(self, interval: Interval, count: int):
        assert session_bar_count(interval, 0, REGULAR_SESSION_MS) == count

    @pytest.mark.parametrize(
        ("interval", "count"),
        [
            (Interval.MIN_1, 210),
            (Interval.MIN_5, 42),
            (Interval.MIN_15, 14),
            (Interval.MIN_30, 7),
        ],
    )
    def test_early_close(self, interval: Interval, count: int):
        assert session_bar_count(interval, 0, EARLY_CLOSE_MS) == count

    def test_daily_session_has_one_bar(self):
        assert session_bar_count(Interval.DAY, 0, REGULAR_SESSION_MS) == 1

    def test_partial_bar_is_not_counted(self):
        assert session_bar_count(Interval.MIN_5, 0, 300_000 + 1) == 1
