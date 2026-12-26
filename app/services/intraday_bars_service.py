"""Intraday OHLCV bar orchestrator: raw parquet cache + Polygon backfill +
Longbridge live bars.

The intraday path is the daily path with a shorter bar and a stricter
window: only the regular trading session is served, and every bar's
timestamp is its *close*.

The two paths share one view of the world:

* **Prices are stored raw** and adjusted on read, exactly as on the daily
  path — the cache holds Polygon's prices verbatim and
  :func:`app.services.adjustments.apply_adjustments` rebuilds the adjusted
  series from the ticker's corporate-action records. ``adjusted=False``
  serves the raw series instead.
* **One symbol era is served at a time.** The era comes from the *daily*
  cache, never from intraday gaps: intraday bars must not straddle the
  seam between two issuers, so the daily path resolves the era and the
  intraday path serves it.
* **Today is served live and never persisted.** Polygon owns settled
  history; Longbridge owns the current session.

The daily cache is warmed by an intraday request when it has to be, so
an intraday read may cost one cheap daily Polygon call.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta
from typing import Any

from app.clients.longbridge import LongbridgeClient
from app.clients.polygon import PolygonClient
from app.config.settings import Settings, ny_from_ts, ny_now
from app.logging_setup import client
from app.services.adjustments import apply_adjustments
from app.services.intervals import Interval, bar_close_ms, session_bar_count
from app.services.intraday_bars_store import IntradayBarsStore
from app.services.market_calendar import MarketCalendar
from app.services.market_data_service import (
    LOOKBACK,
    MarketDataService,
    Segment,
)

log = client()

#: How long an upstream-confirmed empty session counts as fresh. The
#: answer — "the upstream has no bars for this session" — does not change
#: from one request to the next, but it does cost an upstream call.
EMPTY_SESSION_TTL_SECONDS = 300.0

#: How many candles Longbridge returns per request.
MAX_LONGBRIDGE_CANDLES = 1000


class IntradayBarsService:
    """Serves intraday bars: cached history, backfilled on demand."""

    def __init__(
        self,
        settings: Settings,
        *,
        daily: MarketDataService,
        store: IntradayBarsStore | None = None,
        polygon: PolygonClient | None = None,
        longbridge: LongbridgeClient | None = None,
        calendar: MarketCalendar | None = None,
    ) -> None:
        self._settings = settings
        self._daily = daily
        self._store = store or IntradayBarsStore(settings.market_intraday_dir)
        self._polygon = polygon or PolygonClient(settings)
        self._longbridge = longbridge or LongbridgeClient(settings)
        self._calendar = calendar or MarketCalendar(
            settings.market_calendar_name
        )
        #: Per ticker and interval, the monotonic timestamp of the last
        #: upstream check and the sessions the upstream had no data for.
        self._empty_sessions: dict[
            tuple[str, Interval], tuple[float, frozenset[date]]
        ] = {}

    async def aclose(self) -> None:
        """Release the upstream connections this service holds."""
        for name, upstream in (
            ("Polygon", self._polygon),
            ("Longbridge", self._longbridge),
        ):
            try:
                await upstream.aclose()
            except Exception as e:  # noqa: BLE001 — shutdown must not raise
                log.warn("Closing the %s client failed: %s", name, e)

    async def get_bars(
        self,
        ticker: str,
        start: date,
        end: date,
        interval: Interval,
        *,
        adjusted: bool = True,
    ) -> dict[str, Any]:
        """The intraday bars of ``ticker`` over ``[start, end]``.

        The response has the daily path's shape plus an ``interval`` key,
        so the API layer builds it with the same schema builder.
        """
        ticker = ticker.upper()

        if end < start:
            raise ValueError("'to' must be on or after 'from'")

        # The live trading day is the Nasdaq calendar day, not UTC.
        today = Settings.now_ny_date()

        # The cap is checked before anything is asked of an upstream: a
        # window that cannot be served must not cost a request.
        self._check_cap(start, end, interval, today)

        history = await self._daily.resolve_history(ticker, start, end, today)
        segments = history.segments
        served = history.served

        historical_end = min(end, today - timedelta(days=1))
        backfilled_bars = 0
        if served is not None:
            backfilled_bars = await self._backfill(
                ticker, interval, start, historical_end, served, today
            )

        rows: list[dict[str, Any]] = []
        if served is not None:
            cached = await asyncio.to_thread(
                self._store.read_range,
                ticker,
                interval,
                start - LOOKBACK,
                historical_end,
            )
            rows.extend(
                {**row, "source": "cache"}
                for row in cached
                if served.start <= row["date"] <= served.end
                and row["date"] < today
            )

        rows.extend(
            await self._live_bars(
                ticker, interval, start, end, today, served, segments
            )
        )

        if adjusted:
            if served is not None:
                action_end = today
                # The active issuer — the last segment — is still trading,
                # so its era runs up to today even though the cache only
                # holds bars up to the last completed session. An era that
                # has been taken over is bounded by its own last bar.
                era_end = today if served is segments[-1] else served.end
            else:
                action_end = min(end, today)
                era_end = None

            actions = await self._daily.read_actions(
                ticker, history.action_start, action_end
            )
            rows = apply_adjustments(rows, actions, era_end=era_end)
        # The rows may include the pre-window lookback used to size a
        # dividend that opens the window; only the window is returned.
        bars = [row for row in rows if start <= row["date"] <= end]
        bars.sort(key=lambda b: b["timestamp"])

        reaching = [
            s for s in segments if s.start <= end and s.end >= start
        ]
        return {
            "ticker": ticker,
            "from": start,
            "to": end,
            "interval": str(interval),
            "backfilled_bars": backfilled_bars,
            "bars": bars,
            "segments": [
                {"start": s.start, "end": s.end, "bars": s.bars}
                for s in reaching
            ],
            "served_segment": (
                {
                    "start": served.start,
                    "end": served.end,
                    "bars": served.bars,
                }
                if served is not None
                else None
            ),
            "truncated": len(reaching) > 1,
        }

    async def get_bars_batch(
        self,
        tickers: list[str],
        start: date,
        end: date,
        interval: Interval,
        *,
        adjusted: bool = True,
    ) -> dict[str, Any]:
        """Fetch intraday bars for several tickers over the same window.

        The symbols are fetched concurrently, but independently: one
        symbol failing upstream is reported on its own (in ``errors``)
        instead of failing the whole batch.
        """
        semaphore = asyncio.Semaphore(self._settings.max_concurrent_fetches)

        async def fetch(ticker: str) -> dict[str, Any] | Exception:
            async with semaphore:
                try:
                    return await self.get_bars(
                        ticker, start, end, interval, adjusted=adjusted
                    )
                except Exception as e:  # noqa: BLE001 — per-symbol isolation
                    return e

        outcomes = await asyncio.gather(*(fetch(ticker) for ticker in tickers))

        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for ticker, outcome in zip(tickers, outcomes):
            if isinstance(outcome, Exception):
                errors.append({"ticker": ticker, "error": outcome})
            else:
                results.append(outcome)
        return {"results": results, "errors": errors}

    def _check_cap(
        self,
        start: date,
        end: date,
        interval: Interval,
        today: date,
    ) -> None:
        """Reject a window the service will not serve.

        The count is the one the calendar implies — the number of bars a
        regular session holds at this interval — so the limit bounds the
        work before any of it is done.
        """
        limit = self._settings.intraday_max_bars
        now = ny_now()
        total = 0
        for session in self._calendar.sessions_in_range(start, min(end, today)):
            times = self._calendar.session_times(session)
            if times is None:  # pragma: no cover — a session always has hours
                continue
            open_ms = int(times[0].timestamp() * 1000)
            close_ms = int(times[1].timestamp() * 1000)
            bars = session_bar_count(interval, open_ms, close_ms)
            if session == today:
                # Today's session only holds the bars elapsed so far.
                elapsed_ms = int((now - times[0]).total_seconds() * 1000)
                bars = min(bars, max(0, elapsed_ms // interval.duration_ms))
            total += bars

        if total > limit:
            raise ValueError(
                f"a {interval} window of {total} bars is over the "
                f"{limit}-bar limit"
            )

    async def _backfill(
        self,
        ticker: str,
        interval: Interval,
        start: date,
        historical_end: date,
        served: Segment,
        today: date,
    ) -> int:
        """Fetch and persist the sessions the cache does not hold yet.

        Only the served era is fetched, and only the sessions that hold
        neither a bar nor a confirmed-empty answer. The missing sessions
        are grouped into consecutive spans — consecutive *in the session
        list*, so a weekend between two of them does not split a span —
        and each span is fetched with one call.

        A span is written whole or not at all: the client accumulates
        every page before returning, so a failure part-way through a
        span leaves nothing written and the error propagates.
        """
        first = max(start - LOOKBACK, served.start)
        last = min(historical_end, served.end)
        sessions = self._calendar.sessions_in_range(first, last)
        if not sessions:
            return 0

        cached = await asyncio.to_thread(
            self._store.cached_sessions, ticker, interval, first, last
        )
        known_empty, stamp = self._known_empty(ticker, interval)

        covered = set(cached)
        spans = _spans(sessions, covered | known_empty)
        if not spans:
            return 0

        written = 0
        confirmed: set[date] = set()
        for span in spans:
            log.info(
                "Backfilling %s %s from Polygon (%s..%s)",
                ticker, interval, span[0], span[-1],
            )
            bars = await self._polygon.fetch_intraday_bars(
                ticker, interval, span[0], span[-1]
            )
            kept = self._regular_hours(bars, today)
            if kept:
                written += await asyncio.to_thread(
                    self._store.write_bars, ticker, interval, kept
                )
            fetched = {ny_from_ts(int(bar["t"])) for bar in kept}
            confirmed.update(s for s in span if s not in fetched)

        now = time.monotonic()
        self._empty_sessions = {
            key: entry
            for key, entry in self._empty_sessions.items()
            if now - entry[0] < EMPTY_SESSION_TTL_SECONDS
        }
        self._empty_sessions[(ticker, interval)] = (
            stamp,
            frozenset(known_empty | confirmed),
        )
        return written

    def _known_empty(
        self, ticker: str, interval: Interval
    ) -> tuple[set[date], float]:
        """The sessions the upstream is known to have no data for.

        The answer holds for a while: it does not change from one request
        to the next, but it does cost an upstream call.
        """
        cached = self._empty_sessions.get((ticker, interval))
        now = time.monotonic()
        if cached is not None and now - cached[0] < EMPTY_SESSION_TTL_SECONDS:
            return set(cached[1]), cached[0]
        return set(), now

    def _regular_hours(
        self, bars: list[dict[str, Any]], today: date
    ) -> list[dict[str, Any]]:
        """The bars that fall inside their session's regular hours.

        Polygon publishes extended hours, so the window is enforced here:
        a bar is kept only when it starts inside the session it belongs
        to. Today's bars are dropped — today is served live and is never
        persisted.
        """
        kept: list[dict[str, Any]] = []
        for bar in bars:
            start = int(bar["t"])
            session = ny_from_ts(start)
            if session >= today:
                continue
            times = self._calendar.session_times(session)
            if times is None:
                # The exchange did not trade that day.
                continue
            open_ms = int(times[0].timestamp() * 1000)
            close_ms = int(times[1].timestamp() * 1000)
            if not open_ms <= start < close_ms:
                continue
            kept.append(bar)
        return kept

    async def _live_bars(
        self,
        ticker: str,
        interval: Interval,
        start: date,
        end: date,
        today: date,
        served: Segment | None,
        segments: list[Segment],
    ) -> list[dict[str, Any]]:
        """Today's bars, straight from Longbridge.

        They belong to the symbol's *current* issuer, so they are served
        only when the daily era the request resolves to is that issuer's.
        They are never persisted: Polygon owns settled history.
        """
        if not start <= today <= end:
            return []

        times = self._calendar.session_times(today)
        if times is None:
            # A weekend or a holiday: there is no session to serve.
            return []

        open_dt, close_dt = times
        now = ny_now()
        if now < open_dt:
            # The session has not opened yet.
            return []

        if served is not None and served is not segments[-1]:
            return []

        open_ms = int(open_dt.timestamp() * 1000)
        close_ms = int(close_dt.timestamp() * 1000)
        elapsed_ms = int((now - open_dt).total_seconds() * 1000)
        session_bars = session_bar_count(interval, open_ms, close_ms)
        count = min(
            elapsed_ms // interval.duration_ms,
            session_bars,
            MAX_LONGBRIDGE_CANDLES,
        )
        if count <= 0:
            return []

        # Longbridge's candle list ends with the bar still forming, so ask
        # for one extra: otherwise the forming bar takes a slot and the
        # first completed bar of the session is left out.
        requested = min(count + 1, session_bars, MAX_LONGBRIDGE_CANDLES)

        log.info(
            "Fetching today's %s bars for %s from Longbridge", interval, ticker
        )
        candles = await self._longbridge.fetch_session_bars(
            ticker, interval, requested
        )

        rows: list[dict[str, Any]] = []
        for candle in candles:
            bar_start = int(candle["t"])
            if not open_ms <= bar_start < close_ms:
                continue
            rows.append(
                {**self._live_row(ticker, candle, interval), "source": "longbridge"}
            )
        return rows

    @staticmethod
    def _live_row(
        ticker: str, candle: dict[str, Any], interval: Interval
    ) -> dict[str, Any]:
        """Reshape a Longbridge candle to match the cached rows."""
        bar_start = int(candle["t"])
        return {
            "ticker": ticker,
            "date": ny_from_ts(bar_start),
            "timestamp": bar_close_ms(bar_start, interval),
            "open": float(candle["o"]),
            "high": float(candle["h"]),
            "low": float(candle["l"]),
            "close": float(candle["c"]),
            "volume": float(candle.get("v", 0.0)),
            "vwap": float(candle["vw"]) if candle.get("vw") is not None else None,
            "trade_count": int(candle["n"]) if candle.get("n") is not None else None,
        }


def _spans(sessions: list[date], skip: set[date]) -> list[list[date]]:
    """Group the sessions that are not skipped into consecutive runs.

    Consecutive means *adjacent in the list*: a weekend between two
    sessions does not split a span, because the upstream is asked for the
    span's first and last date and covers the days between them. A
    session that is already covered does split a span: it is a hole in
    the cache that has already been repaired.
    """
    spans: list[list[date]] = []
    current: list[date] = []
    for session in sessions:
        if session in skip:
            if current:
                spans.append(current)
                current = []
        else:
            current.append(session)
    if current:
        spans.append(current)
    return spans
