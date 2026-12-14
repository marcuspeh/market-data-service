"""Typed responses for the market-data-service proxy.

These mirror the JSON shapes returned by the FastAPI app in
``app/api/constituents.py``, ``app/api/market_data.py`` and
``app/api/market_calendar.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as _date, datetime, timezone
from typing import Optional


@dataclass
class ConstituentsResponse:
    """Snapshot of an ETF's holdings for a specific calendar date."""

    symbol: str
    date: _date
    constituents: list[str]
    source: str


@dataclass
class ConstituentSnapshot:
    """One snapshot's holdings inside a requested date range."""

    date: _date
    constituents: list[str]


@dataclass
class ConstituentsRangeResponse:
    """Snapshots of an ETF's holdings across a closed date range.

    Dates with no stored snapshot in the range are omitted from
    ``snapshots``.
    """

    symbol: str
    from_: _date
    to: _date
    snapshots: list[ConstituentSnapshot]
    source: str


@dataclass
class Bar:
    """One OHLCV bar for a ticker.

    A bar's identity is ``timestamp`` (epoch milliseconds at the bar's
    close time). Daily bars carry NY midnight; minute / hour bars carry
    the actual close time. There is no separate ``date`` field —
    callers who need a calendar day for a daily bar should derive it
    via ``datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)``
    or convert to US/Eastern explicitly.
    """

    ticker: str
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: Optional[float] = None
    trade_count: Optional[int] = None
    source: str = ""  # "cache" or "longbridge"

    @property
    def timestamp_utc(self) -> datetime:
        """Bar close time as a UTC ``datetime``."""
        return datetime.fromtimestamp(self.timestamp / 1000, tz=timezone.utc)


@dataclass
class Segment:
    """One issuer's run of bars inside a symbol's cached history.

    A ticker symbol gets reused, so a symbol's history can cover two
    companies. Each segment is one issuer's run, separated from the next
    by a symbol-era boundary.
    """

    start: _date
    end: _date
    bars: int


@dataclass
class BarsResponse:
    """OHLCV bars for a ticker across a closed date range."""

    ticker: str
    from_: _date
    to: _date
    backfilled_bars: int
    bars: list[Bar]
    #: The issuers' runs of bars the requested window reaches into.
    segments: list[Segment] = field(default_factory=list)
    #: The segment the bars belong to. The bars of the other segments are
    #: not served — they are a different security.
    served_segment: Optional[Segment] = None
    #: True when the requested window reaches into more than one segment,
    #: so the bars of the other segments are withheld.
    truncated: bool = False
    #: The bar size the bars came in ("1d", "1m", "5m", "15m", "30m").
    #: Read defensively: a proxy that predates the field leaves it "1d".
    interval: str = "1d"

    # Field aliases for round-tripping the API's JSON without renaming.
    # ``from`` is a Python keyword, so the wire name is exposed via the
    # ``from_`` constructor argument and the ``from`` property below.
    @property
    def from_date(self) -> _date:
        return self.from_

    @property
    def to_date(self) -> _date:
        return self.to


@dataclass
class SymbolError:
    """A symbol of a batch that could not be served."""

    ticker: str
    status_code: int
    detail: str


@dataclass
class BatchBarsResponse:
    """Bars for every symbol of a batch that could be served.

    ``results`` and ``errors`` together account for every requested
    symbol: a symbol that failed upstream is listed in ``errors``
    instead of failing the whole request.
    """

    results: list[BarsResponse]
    errors: list[SymbolError]


@dataclass
class MarketCalendarResponse:
    """The market session status of a single calendar date.

    Invariants relied on by callers:

    * ``is_trading_day`` is true exactly when ``status`` is ``regular``
      or ``early_close``.
    * ``is_early_close`` implies ``is_trading_day``.
    * ``is_holiday`` means "a weekday on which the exchange did not
      trade" — a weekend is *not* a holiday.
    * ``open`` / ``close`` are set exactly when the exchange held a
      session.
    """

    date: _date
    status: str
    is_trading_day: bool
    is_holiday: bool
    is_early_close: bool
    open: Optional[datetime] = None
    close: Optional[datetime] = None
