"""Bar intervals shared by the daily and intraday paths.

An interval is a plain string on the wire (``1d``, ``1m``, ``5m``, ``15m``,
``30m``) so it can be used directly as a FastAPI query parameter and
round-trips through the API and the SDKs without a second mapping.

Every interval also carries the Polygon aggregate ``(multiplier, timespan)``
pair and its duration in milliseconds, because a bar's timestamp is its
*close*: ``bar_start + duration_ms``.

This module deliberately imports nothing from :mod:`app.clients`.  The
Longbridge ``Period`` map stays with the Longbridge client, so the two
vendor mappings stay where each vendor's client can be read and changed.
"""
from __future__ import annotations

from enum import Enum
from typing import Self

MINUTE_MS = 60_000
DAY_MS = 86_400_000


class Interval(str, Enum):
    """A bar interval, usable as a plain string.

    The value of each member is the wire string (``"5m"``), so
    ``Interval("5m")`` resolves to a member and ``str(Interval.DAY)`` is
    ``"1d"``.
    """

    def __new__(
        cls,
        value: str,
        multiplier: int,
        timespan: str,
        duration_ms: int,
    ) -> Self:
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj.polygon_multiplier = multiplier
        obj.polygon_timespan = timespan
        obj.duration_ms = duration_ms
        return obj

    def __str__(self) -> str:
        return self.value

    @property
    def is_intraday(self) -> bool:
        """True for the sub-daily intervals."""
        return self.polygon_timespan == "minute"

    DAY = ("1d", 1, "day", DAY_MS)
    MIN_1 = ("1m", 1, "minute", MINUTE_MS)
    MIN_5 = ("5m", 5, "minute", 5 * MINUTE_MS)
    MIN_15 = ("15m", 15, "minute", 15 * MINUTE_MS)
    MIN_30 = ("30m", 30, "minute", 30 * MINUTE_MS)


def bar_close_ms(bar_start: int, interval: Interval) -> int:
    """The close timestamp of the bar starting at ``bar_start``."""
    return bar_start + interval.duration_ms


def session_bar_count(interval: Interval, open_ms: int, close_ms: int) -> int:
    """How many whole bars fit in a session window.

    For the intraday intervals this is the session length divided by the
    interval duration, rounded down: a bar never straddles the open or the
    close.  A daily interval yields one bar per session, because the daily
    bar spans the whole session rather than the open-to-close window.
    """
    if interval is Interval.DAY:
        return 1
    return (close_ms - open_ms) // interval.duration_ms
