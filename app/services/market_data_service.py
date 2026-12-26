"""Daily OHLCV bar orchestrator: raw parquet cache + Polygon backfill + Longbridge live bar.

Bars are persisted exactly as the upstreams publish them. Splits and
cash dividends live in a separate store
(:mod:`app.services.corporate_actions_store`) and the adjusted view is
rebuilt on every read by :func:`app.services.adjustments.apply_adjustments`
(unless the caller asks for the unadjusted, raw view with
``adjusted=False``). Stored prices therefore never move, and
reconciliation is a cheap corporate-action sync instead of a price
rewrite.

Today's bar comes from Longbridge, goes through the same read path
(including adjustment, unless the caller asks for the unadjusted view),
and is never persisted — Polygon owns settled history.

Symbol eras
------------
A ticker symbol gets reused: the upstream keeps each issuer's history
under the symbol it traded with, so one symbol can cover two companies
(``MON`` was Monsanto, then a different issuer). The cache therefore
holds *segments* — one issuer's run of bars — separated by symbol-era
boundaries, and a request is served from a single segment.

Mixing two issuers into one series is not a price-basis problem an
adjustment can reconcile: they are different securities. A consumer
walking the series would read the seam as a 70-92% market move that never
happened, and mark its portfolio against it.

Adjustment basis
----------------
The returned series is anchored at the served segment's last bar, so a
bar's price depends on the data and not on the window it was asked for.
An action recorded for a different issuer never touches these bars, and a
dividend's cash is converted into the issuer's own share basis before it
is sized against the prior close.
"""
import asyncio
import time
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Any

from app.clients.longbridge import LongbridgeClient, LongbridgeError
from app.clients.polygon import PolygonClient, PolygonError
from app.config.settings import Settings, ny_from_ts
from app.logging_setup import client
from app.services.adjustments import (
    apply_adjustments,
    dividend_action,
    split_action,
)
from app.services.corporate_actions_store import CorporateActionsStore
from app.services.market_bars_store import MarketBarsStore
from app.services.market_calendar import MarketCalendar

log = client()

#: Extra calendar days read before ``start`` so a dividend whose ex-date
#: opens the requested window still has a prior close to be sized against.
LOOKBACK = timedelta(days=10)

#: Trailing window the daily backfill refreshes corporate actions over.
ACTION_REFRESH_DAYS = 30

#: How long a corporate-action sync counts as fresh for a ticker. Actions
#: are re-synced on every read because a split or dividend can be declared
#: at any time; the TTL keeps a burst of requests from turning into a burst
#: of upstream calls.
ACTION_SYNC_TTL_SECONDS = 300.0

#: How long an upstream-confirmed hole counts as fresh. The answer — "the
#: upstream has no bars for this span" — does not change from one request
#: to the next, but it does cost an upstream call.
BOUNDARY_TTL_SECONDS = 300.0

#: How many sessions a hole has to span to be a symbol-era boundary.
#:
#: An illiquid issuer misses sessions all the time, and those gaps are
#: not seams between two securities — they are the same issuer, still
#: trading thinly. A symbol changes hands only after the symbol has been
#: unused for a while, which is what a long gap means: the upstream has
#: no bars for the whole stretch because nobody traded the symbol.
ERA_GAP_MIN_SESSIONS = 30


@dataclass(frozen=True)
class Segment:
    """One issuer's run of cached bars.

    A symbol's cache can hold several issuers' histories, because ticker
    symbols get reused. A segment is one issuer's run — the bars between
    two symbol-era boundaries.
    """

    start: date
    end: date
    bars: int


@dataclass(frozen=True)
class ResolvedHistory:
    """The settled history a request resolves to.

    The cached bars of the served era, together with the era boundaries
    the request resolved to. The intraday path serves the same era, so
    it needs the same resolution.
    """

    rows: list[dict[str, Any]]
    backfilled_bars: int
    segments: list[Segment]
    served: Segment | None
    action_start: date


class MarketDataService:
    def __init__(
        self,
        settings: Settings,
        store: MarketBarsStore | None = None,
        actions_store: CorporateActionsStore | None = None,
        polygon: PolygonClient | None = None,
        longbridge: LongbridgeClient | None = None,
        calendar: MarketCalendar | None = None,
    ) -> None:
        self._settings = settings
        self._store = store or MarketBarsStore(settings.market_data_dir)
        self._actions = actions_store or CorporateActionsStore(
            settings.corporate_actions_dir
        )
        self._polygon = polygon or PolygonClient(settings)
        self._longbridge = longbridge or LongbridgeClient(settings)
        self._calendar = calendar or MarketCalendar(
            settings.market_calendar_name
        )
        self._store.ensure_raw_basis()
        #: Monotonic timestamp of the last corporate-action sync per ticker.
        self._action_synced_at: dict[str, float] = {}
        #: The window each ticker's last action sync covered.
        self._action_synced_window: dict[str, tuple[date, date]] = {}
        #: Per ticker, the monotonic timestamp of the last upstream check
        #: and the holes the upstream had no data for.
        self._empty_holes: dict[str, tuple[float, frozenset]] = {}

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

    async def resolve_history(
        self,
        ticker: str,
        start: date,
        end: date,
        today: date,
    ) -> ResolvedHistory:
        """Resolve the settled history a request is served from.

        The cache is read, its holes are repaired or confirmed empty, its
        uncovered edges are backfilled, and the symbol era the request
        resolves to is picked. The intraday path serves the same era, so
        it reuses this resolution instead of resolving one of its own:
        the eras come from the daily cache, and intraday bars must not
        straddle the seam between two issuers.

        ``today`` is passed in rather than read from the clock so the
        caller controls it — the daily and the intraday path have to
        resolve the same era for the same request.
        """
        historical_end = min(end, today - timedelta(days=1))
        action_start = start - LOOKBACK

        if start > historical_end:
            # The request reaches no settled session, so there is no era
            # to resolve and nothing to read.
            return ResolvedHistory([], 0, [], None, action_start)

        rows: list[dict[str, Any]] = []
        backfilled_bars = 0
        segments: list[Segment] = []
        served: Segment | None = None

        cache_start = start - LOOKBACK
        window = await asyncio.to_thread(
            self._store.read_window,
            ticker,
            cache_start,
            historical_end,
            before=today,
        )

        # A hole inside the cached extent is either missing data or the
        # seam between two issuers' histories. The upstream knows
        # which: the holes it still has are missing data — and the same
        # fetch repairs them.
        gaps = self._gaps(window.dates)
        repaired, confirmed = await self._confirm_holes(
            ticker, gaps, today
        )
        backfilled_bars += repaired

        # Extend the uncovered edges of the request.
        backfill = self._backfill_window(
            cache_start, historical_end, window.extent
        )
        if backfill is not None:
            backfilled_bars += await self._backfill_bars(
                ticker, backfill[0], backfill[1], today
            )

        if repaired or backfill is not None:
            # The writes above moved the cache on, and the window was
            # read before them — so it is read again once they land.
            window = await asyncio.to_thread(
                self._store.read_window,
                ticker,
                cache_start,
                historical_end,
                before=today,
            )
            gaps = self._gaps(window.dates)

        # Whatever is still missing is a hole the upstream has no data
        # for. The ones spanning enough sessions are symbol-era
        # boundaries; the shorter ones are an illiquid issuer's gaps.
        if confirmed:
            empty = {(first, last) for _, first, last, _ in gaps}
            self._empty_holes[ticker] = (
                time.monotonic(),
                frozenset(empty),
            )
        boundaries = {
            (first, last)
            for _, first, last, sessions in gaps
            if sessions >= ERA_GAP_MIN_SESSIONS
        }

        segments = self._segments(window.dates, gaps, boundaries)
        served = self._resolve_segment(segments, start, end)
        if served is not None:
            action_start = served.start - LOOKBACK

        # Corporate actions are refreshed independently of the bar
        # backfill: a split or dividend can be declared at any time, so
        # a warm cache must still pick it up. The TTL stops a burst of
        # requests from turning into a burst of upstream calls.
        #
        # The window is the era's own history up to today, not the
        # request's: the records on disk are what the adjustment is
        # computed from, so a window bounded by the request would let
        # two requests for the same era read different records — and
        # price the same bar differently.
        #
        # A failed sync is not fatal: the bars are cached either way,
        # so they are served with the actions already on disk rather
        # than failing the read because the actions endpoint is down.
        try:
            await self._sync_actions(ticker, action_start, today)
        except PolygonError as e:
            log.error(
                "Corporate action refresh failed for %s: %s", ticker, e
            )

        # The adjustment is a property of the issuer's history, not of
        # the request: a dividend is sized against the close that
        # preceded it, which may sit outside the requested window. So
        # the era's own bars are read when the request does not already
        # cover them.
        segment_rows = window.rows
        if served is not None and (
            served.start < cache_start or served.end > historical_end
        ):
            era_window = await asyncio.to_thread(
                self._store.read_window,
                ticker,
                served.start,
                served.end,
                before=today,
            )
            segment_rows = era_window.rows

        rows.extend(
            {**row, "source": "cache"}
            for row in segment_rows
            if row["date"] < today
            and served is not None
            and served.start <= row["date"] <= served.end
        )

        return ResolvedHistory(
            rows, backfilled_bars, segments, served, action_start
        )

    async def read_actions(
        self, ticker: str, start: date, end: date
    ) -> list[dict[str, Any]]:
        """The ticker's corporate-action records over [start, end].

        The intraday path prices its bars the same way the daily path
        does, so it reads the same records from the same store.
        """
        return await asyncio.to_thread(self._actions.read, ticker, start, end)

    async def get_bars(
        self,
        ticker: str,
        start: date,
        end: date,
        *,
        adjusted: bool = True,
    ) -> dict[str, Any]:
        ticker = ticker.upper()

        if end < start:
            raise ValueError("'to' must be on or after 'from'")

        # The live trading day is the Nasdaq calendar day, not UTC.
        today = Settings.now_ny_date()

        history = await self.resolve_history(ticker, start, end, today)
        rows = history.rows
        backfilled_bars = history.backfilled_bars
        segments = history.segments
        served = history.served
        # The records that apply to the served bars are the ones from the
        # era's own start: a dividend is sized against the close that
        # preceded it, and the cash of one is stored in today's share
        # basis, so it is brought back into the era's own basis before it
        # is sized (see ``adjustments._cash_scale``).
        action_start = history.action_start

        # The live bar belongs to the symbol's *current* issuer — the last
        # segment. Serving it next to an earlier issuer's bars would splice
        # two securities together again. When no segment resolves for the
        # request, no cached bar is served at all, so the live bar stands
        # alone and is not a splice either.
        live_is_current = served is None or served is segments[-1]
        if start <= today <= end and live_is_current:
            log.info(
                "Fetching today's daily bar for %s from Longbridge", ticker
            )
            try:
                today_bar = await self._longbridge.fetch_today_bar(ticker)
            except LongbridgeError as e:
                log.error("Longbridge fetch failed for %s: %s", ticker, e)
                raise

            if today_bar is not None:
                live_row = self._normalize_today_bar(today_bar, ticker)
                if live_row["date"] != today:
                    # The upstream's latest completed session isn't today's
                    # (before the open, or on a weekend/holiday). That bar
                    # is already in the cache, so serving it again would
                    # duplicate the date and leave today missing.
                    log.info(
                        "Ignoring Longbridge bar for %s dated %s; "
                        "today is %s",
                        ticker, live_row["date"], today,
                    )
                elif any(row["date"] == today for row in rows):
                    log.info(
                        "Ignoring Longbridge bar for %s; %s is already cached",
                        ticker, today,
                    )
                else:
                    rows.append({**live_row, "source": "longbridge"})
            else:
                log.info("Longbridge returned no bar for %s today", ticker)

        if adjusted:
            if served is not None:
                action_end = today
                # The active issuer — the last segment — is still trading,
                # so its era runs up to today even though the cache only
                # holds bars up to the last completed session. A split or
                # dividend dated today belongs to it and adjusts the bars
                # before it. Only an era that has been taken over is
                # bounded by its own last bar.
                era_end = today if served is segments[-1] else served.end
            else:
                action_end = min(end, today)
                era_end = None

            actions = await asyncio.to_thread(
                self._actions.read, ticker, action_start, action_end
            )
            rows = apply_adjustments(rows, actions, era_end=era_end)
        # ``rows`` may include the pre-window lookback used to size a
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
        *,
        adjusted: bool = True,
    ) -> dict[str, Any]:
        """Fetch bars for several tickers over the same window.

        The symbols are fetched concurrently, but independently: one
        symbol failing upstream is reported on its own (in ``errors``)
        instead of failing the whole batch.
        """
        semaphore = asyncio.Semaphore(self._settings.max_concurrent_fetches)

        async def fetch(ticker: str) -> dict[str, Any] | Exception:
            async with semaphore:
                try:
                    return await self.get_bars(
                        ticker, start, end, adjusted=adjusted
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

    async def backfill_yesterday(self, ticker: str) -> int:
        """Fetch yesterday's daily bar from Polygon and persist it raw.

        Corporate actions are refreshed over a trailing window on the
        same pass so a newly declared split or dividend shows up in the
        next read without waiting for the weekly reconciliation.
        """
        ticker = ticker.upper()
        today = Settings.now_ny_date()
        yesterday = today - timedelta(days=1)
        try:
            bars = await self._polygon.fetch_daily_bars(
                ticker, yesterday, yesterday
            )
        except PolygonError as e:
            log.error("Polygon fetch for %s yesterday failed: %s", ticker, e)
            return 0
        if not bars:
            log.info("Polygon returned no bar for %s on %s", ticker, yesterday)
            return 0

        await asyncio.to_thread(self._store.write_bars, ticker, bars)
        try:
            await self._sync_actions(
                ticker, today - timedelta(days=ACTION_REFRESH_DAYS), today
            )
        except PolygonError as e:
            log.error("Corporate action refresh failed for %s: %s", ticker, e)

        log.info("Cached %s %s from Polygon", ticker, yesterday)
        return 1

    async def reconcile_ticker(self, ticker: str) -> dict[str, Any]:
        """Bring a ticker's corporate actions current and extend its cache.

        Raw prices never need re-basing, so reconciliation only has to
        (a) merge the split/dividend records Polygon publishes for the
        cached window, (b) fill the trading days between the newest
        cached bar and yesterday, and (c) repair the holes in the cached
        extent that are missing data. All three steps only ever add or
        replace individual records, so a partial upstream response can
        never destroy cached history.
        """
        ticker = ticker.upper()
        today = Settings.now_ny_date()
        historical_end = today - timedelta(days=1)

        extent = await asyncio.to_thread(
            self._store.cached_extent, ticker, before=today
        )
        if extent is None:
            log.info("No cached bars for %s; nothing to reconcile", ticker)
            return {
                "ticker": ticker,
                "status": "no_cached_data",
                "actions_fetched": 0,
                "actions_stored": 0,
                "bars_written": 0,
            }

        first, last = extent
        log.info("Reconciling %s: cached %s..%s", ticker, first, last)

        try:
            fetched = await self._fetch_actions(ticker, first, historical_end)
        except PolygonError as e:
            log.error("Polygon action fetch for %s failed: %s", ticker, e)
            return {
                "ticker": ticker,
                "status": "error",
                "actions_fetched": 0,
                "actions_stored": 0,
                "bars_written": 0,
                "error": str(e),
            }

        actions_stored = await asyncio.to_thread(
            self._actions.upsert, ticker, fetched
        )

        bars_written = 0
        try:
            if last < historical_end:
                # The cache stops short of the window's end: extend it.
                bars_written = await self._backfill_bars(
                    ticker, last + timedelta(days=1), historical_end, today
                )
            else:
                # The cache already reaches the end of the window, so a hole
                # in its interior is the only thing left to repair. The
                # hole is refetched on its own: the covered window holds
                # every bar already, and refetching it all would rewrite
                # history the upstream has not changed.
                cached_dates = await asyncio.to_thread(
                    self._store.cached_dates, ticker, first, last
                )
                for hole_start, hole_end in self._missing_data_holes(
                    cached_dates
                ):
                    bars_written += await self._backfill_bars(
                        ticker, hole_start, hole_end, today
                    )
        except PolygonError as e:
            log.error("Polygon bar refresh for %s failed: %s", ticker, e)
            return {
                "ticker": ticker,
                "status": "error",
                "actions_fetched": len(fetched),
                "actions_stored": actions_stored,
                "bars_written": bars_written,
                "error": str(e),
            }

        return {
            "ticker": ticker,
            "status": "synced",
            "actions_fetched": len(fetched),
            "actions_stored": actions_stored,
            "bars_written": bars_written,
        }

    async def reconcile_all(self) -> dict[str, dict[str, Any]]:
        """Reconcile every ticker that has cached bars."""
        results: dict[str, dict[str, Any]] = {}
        for ticker in self._store.list_tickers():
            try:
                results[ticker] = await self.reconcile_ticker(ticker)
            except Exception as e:  # noqa: BLE001 — one bad ticker shouldn't stop the rest
                log.error("Reconciliation failed for %s: %s", ticker, e)
                results[ticker] = {
                    "ticker": ticker,
                    "status": "error",
                    "actions_fetched": 0,
                    "actions_stored": 0,
                    "bars_written": 0,
                    "error": str(e),
                }
        return results

    async def _backfill_bars(
        self, ticker: str, start: date, end: date, today: date
    ) -> int:
        """Fetch raw bars from Polygon and persist the settled ones.

        Returns the number of bar dates that were not already cached —
        the count of *new* history, not the count of rows fetched.
        """
        log.info("Backfilling %s from Polygon (%s..%s)", ticker, start, end)
        try:
            polygon_bars = await self._polygon.fetch_daily_bars(
                ticker, start, end
            )
        except PolygonError as e:
            log.error("Polygon fetch failed for %s: %s", ticker, e)
            raise

        # Polygon can return today's intraday bar; only settled days are
        # persisted (today's bar is served live from Longbridge).
        persistable = [b for b in polygon_bars if self._bar_date_ny(b) < today]
        if not persistable:
            return 0
        return await asyncio.to_thread(
            self._store.write_bars, ticker, persistable
        )

    async def _fetch_actions(
        self, ticker: str, start: date, end: date
    ) -> list[dict[str, Any]]:
        """Fetch + normalise splits and cash dividends for ``start..end``."""
        if end < start:
            return []

        splits = await self._polygon.fetch_splits(ticker, start, end)
        dividends = await self._polygon.fetch_dividends(ticker, start, end)

        actions: list[dict[str, Any]] = []
        for payload in splits:
            action = split_action(payload)
            if action is not None:
                actions.append(action)
        for payload in dividends:
            action = dividend_action(payload)
            if action is not None:
                actions.append(action)
        return actions

    async def _sync_actions(self, ticker: str, start: date, end: date) -> int:
        """Refresh and persist corporate actions for ``start..end``.

        Skipped when a sync covering the same window ran within
        :data:`ACTION_SYNC_TTL_SECONDS`, so a burst of reads doesn't turn
        into a burst of upstream calls. A different window always syncs —
        the cached window wouldn't cover it.

        The read path consumes the era's own history, so that is the
        window the caller asks for: the records on disk are what the
        adjustment is computed from, and a window bounded by the request
        would let two requests for the same era read different records.
        """
        if end < start:
            return 0

        now = time.monotonic()
        last = self._action_synced_at.get(ticker)
        if (
            last is not None
            and now - last < ACTION_SYNC_TTL_SECONDS
            and self._action_synced_window.get(ticker) == (start, end)
        ):
            return 0

        actions = await self._fetch_actions(ticker, start, end)
        stored = await asyncio.to_thread(self._actions.upsert, ticker, actions)
        self._action_synced_at[ticker] = now
        self._action_synced_window[ticker] = (start, end)
        return stored

    def _backfill_window(
        self,
        start: date,
        end: date,
        extent: tuple[date, date] | None,
    ) -> tuple[date, date] | None:
        """Smallest Polygon range that fills the cache's uncovered edges.

        The cache's edges are sessions, but the request's edges are
        calendar days: a request that ends on a Saturday reaches no
        session past the last cached bar. Comparing raw dates would call
        that edge uncovered and refetch the whole history for nothing, so
        an edge counts as uncovered only when it holds a session.

        Interior holes are deliberately left alone: ``write_bars`` always
        persists a whole fetched range, so a gap inside the cached extent
        is a non-trading day (weekend / holiday), not a missing bar.
        """
        if extent is None:
            return (start, end)

        first, last = extent
        left = (
            self._calendar.sessions_in_range(start, first - timedelta(days=1))
            if start < first
            else []
        )
        right = (
            self._calendar.sessions_in_range(last + timedelta(days=1), end)
            if last < end
            else []
        )
        if left and right:
            # The cache is an interior slice of the request.
            return (start, end)
        if left:
            return (start, min(end, first - timedelta(days=1)))
        if right:
            return (max(start, last + timedelta(days=1)), end)
        return None

    def _gaps(self, dates: list[date]) -> list[tuple[int, date, date, int]]:
        """Every hole between consecutive cached bars.

        Returns ``(index, first_missing, last_missing, sessions)`` tuples,
        where ``index`` is the position in ``dates`` the hole follows and
        ``sessions`` is how many exchange sessions it spans. A weekend or
        a holiday is not a hole: the calendar lists only the sessions the
        exchange actually held.
        """
        if len(dates) < 2:
            return []

        sessions = self._calendar.sessions_in_range(dates[0], dates[-1])
        gaps: list[tuple[int, date, date, int]] = []
        cursor = 0
        for index, (first, second) in enumerate(pairwise(dates)):
            while cursor < len(sessions) and sessions[cursor] <= first:
                cursor += 1
            start = cursor
            while cursor < len(sessions) and sessions[cursor] < second:
                cursor += 1
            if cursor > start:
                gaps.append(
                    (index, sessions[start], sessions[cursor - 1], cursor - start)
                )
        return gaps

    async def _confirm_holes(
        self,
        ticker: str,
        gaps: list[tuple[int, date, date, int]],
        today: date,
    ) -> tuple[int, bool]:
        """Fetch what the upstream has for the holes, and write it.

        The upstream is asked once for the span that covers every hole it
        has not been asked about yet. Whatever comes back is written; the
        holes that stay empty are the ones the upstream has no data for.

        Returns the number of new bars written, and whether the upstream
        confirmed the holes are empty. A check that failed confirms
        nothing: the hole stays unknown, so the next request asks again.
        """
        holes = {(first, last) for _, first, last, _ in gaps}
        if not holes:
            return 0, True

        now = time.monotonic()
        cached = self._empty_holes.get(ticker)
        known = (
            set(cached[1]) & holes
            if cached is not None
            and now - cached[0] < BOUNDARY_TTL_SECONDS
            else set()
        )
        unknown = holes - known
        if not unknown:
            # Every hole was confirmed empty by an earlier request.
            return 0, True

        first = min(h[0] for h in unknown)
        last = max(h[1] for h in unknown)
        log.info(
            "Checking %s for bars between %s and %s", ticker, first, last
        )
        try:
            bars = await self._polygon.fetch_daily_bars(ticker, first, last)
        except PolygonError as e:
            # The upstream could not be asked, so the hole is unknown. It
            # is left alone: serving across a seam that may be one is the
            # worse mistake, and the response says so through ``truncated``.
            log.warn(
                "Could not check whether %s has bars between %s and %s: %s",
                ticker, first, last, e,
            )
            return 0, False

        persistable = [b for b in bars if self._bar_date_ny(b) < today]
        if not persistable:
            # The upstream has no bars for these holes: they are empty.
            return 0, True
        written = await asyncio.to_thread(
            self._store.write_bars, ticker, persistable
        )
        return written, True

    @staticmethod
    def _segments(
        dates: list[date],
        gaps: list[tuple[int, date, date, int]],
        boundaries: set[tuple[date, date]],
    ) -> list[Segment]:
        """Split the cached dates into one run per issuer."""
        if not dates:
            return []

        splits = {
            index
            for index, first, last, _ in gaps
            if (first, last) in boundaries
        }
        segments: list[Segment] = []
        start = 0
        for index in range(len(dates) - 1):
            if index in splits:
                segments.append(
                    Segment(dates[start], dates[index], index - start + 1)
                )
                start = index + 1
        segments.append(Segment(dates[start], dates[-1], len(dates) - start))
        return segments

    @staticmethod
    def _resolve_segment(
        segments: list[Segment], start: date, end: date
    ) -> Segment | None:
        """The segment a request resolves to.

        A request that spans several issuers is served the one holding its
        end date — the symbol's most recent issuer as of the window's end.
        When the end date falls in a hole, the latest segment the request
        reaches into is served.
        """
        for segment in segments:
            if segment.start <= end <= segment.end:
                return segment
        reaching = [
            s for s in segments if s.start <= end and s.end >= start
        ]
        return reaching[-1] if reaching else None

    def _missing_data_holes(
        self, dates: list[date]
    ) -> list[tuple[date, date]]:
        """The holes in a cached extent that are missing data.

        The calendar decides what a hole is: a session the exchange held
        that the cache does not hold is missing data, whatever the bars
        around it look like. A weekend or a holiday simply has no
        session, so it never reads as a hole.

        A hole spanning many sessions is the seam between two issuers'
        histories rather than a gap in one issuer's history — the symbol
        changed hands — so it is left alone, the same rule the read path
        uses to split eras. A hole that wide is only filled when someone
        reads the symbol: the read path asks the upstream about every
        hole it has not already confirmed empty, so it repairs a long
        gap the upstream does have bars for. Refetching it here would
        cost a request per era of every ticker in the universe, every
        week, to learn what the read path already knows.
        """
        return [
            (first, last)
            for _, first, last, sessions in self._gaps(dates)
            if sessions < ERA_GAP_MIN_SESSIONS
        ]

    @staticmethod
    def _bar_date_ny(bar: dict[str, Any]) -> date:
        """Nasdaq calendar date for a Polygon-shaped bar."""
        return ny_from_ts(int(bar["t"]))

    @staticmethod
    def _normalize_today_bar(bar: dict[str, Any], ticker: str) -> dict[str, Any]:
        """Reshape a Longbridge bar dict to match cache / Polygon rows."""
        ts_ms = int(bar["t"])
        bar_date = ny_from_ts(ts_ms)
        return {
            "ticker": ticker,
            "date": bar_date,
            "timestamp": ts_ms,
            "open": float(bar["o"]),
            "high": float(bar["h"]),
            "low": float(bar["l"]),
            "close": float(bar["c"]),
            "volume": float(bar.get("v", 0.0)),
            "vwap": float(bar["vw"]) if bar.get("vw") is not None else None,
            "trade_count": int(bar["n"]) if bar.get("n") is not None else None,
        }
