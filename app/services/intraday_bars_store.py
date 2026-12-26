"""Parquet-backed store for intraday OHLCV bars.

Intraday bars live in their own cache root, separate from the daily one:

    <base_dir>/AAPL/1m/2024-06.parquet
    <base_dir>/AAPL/5m/2024-06.parquet
    <base_dir>/MSFT/1m/2024-06.parquet

The root is separate so the daily cache's ``.price_basis`` wipe logic is
untouched — there is no legacy intraday data to discard, so no basis
marker is needed.

Files are **monthly** rather than yearly: a chart of a few days reads a
few thousand rows instead of a year's worth, and an on-demand backfill
writes each month exactly once.

Schema:

    date        : date32   (the ET session date of the bar)
    ticker      : string
    bar_start   : int64    (the raw upstream ``t``, the bar's start)
    timestamp   : int64    (the bar's close: bar_start + duration)
    open/high/low/close : double
    volume      : double
    vwap        : double (nullable)
    trade_count : int64  (nullable)

Rows are sorted ascending by ``bar_start`` inside each file and deduped
on ``bar_start``, last write wins — so a bar that is refetched replaces
the one already held rather than sitting next to it.

Prices are stored **raw**, exactly as Polygon publishes them; the
split/dividend back-adjustment happens at read time, as on the daily
path.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from app.config.settings import ny_from_ts
from app.logging_setup import client
from app.services.intervals import Interval, bar_close_ms
from app.services.parquet_io import file_lock, write_parquet_atomic
from app.symbols import normalise_symbol

log = client()

DATE_COL = "date"
TICKER_COL = "ticker"
BAR_START_COL = "bar_start"
TIMESTAMP_COL = "timestamp"
OPEN_COL = "open"
HIGH_COL = "high"
LOW_COL = "low"
CLOSE_COL = "close"
VOLUME_COL = "volume"
VWAP_COL = "vwap"
TRADE_COUNT_COL = "trade_count"

COLUMNS = [
    DATE_COL,
    TICKER_COL,
    BAR_START_COL,
    TIMESTAMP_COL,
    OPEN_COL,
    HIGH_COL,
    LOW_COL,
    CLOSE_COL,
    VOLUME_COL,
    VWAP_COL,
    TRADE_COUNT_COL,
]

NULLABLE_COLUMNS = [VWAP_COL, TRADE_COUNT_COL]

_MONTH_COL = "_month"


class IntradayBarsStore:
    """Cache of intraday bars, one parquet file per ticker/interval/month."""

    def __init__(self, base_dir: str | Path):
        self._base_dir = Path(base_dir)

    def path_for(self, ticker: str, interval: Interval, month: str) -> Path:
        """The parquet file holding ``month`` (``"YYYY-MM"``) of a ticker."""
        return (
            self._base_dir
            / normalise_symbol(ticker)
            / str(interval)
            / f"{month}.parquet"
        )

    def list_months(self, ticker: str, interval: Interval) -> list[str]:
        """The ``"YYYY-MM"`` months cached for a ticker, ascending."""
        interval_dir = self._base_dir / normalise_symbol(ticker) / str(interval)
        if not interval_dir.exists():
            return []
        return sorted(
            p.stem
            for p in interval_dir.glob("*.parquet")
            if _is_month(p.stem)
        )

    def read_range(
        self,
        ticker: str,
        interval: Interval,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        """The cached bars whose session date falls in ``[start, end]``.

        Months missing from disk contribute nothing — they aren't errors.
        """
        rows: list[dict[str, Any]] = []
        for month in _months_between(start, end):
            path = self.path_for(ticker, interval, month)
            if not path.exists():
                continue
            df = pd.read_parquet(path)
            if df.empty:
                continue
            for row in df.to_dict(orient="records"):
                if start <= _row_date(row) <= end:
                    rows.append(_normalise_row(row))
        rows.sort(key=lambda row: row[BAR_START_COL])
        return rows

    def cached_sessions(
        self,
        ticker: str,
        interval: Interval,
        start: date,
        end: date,
    ) -> list[date]:
        """The session dates that hold at least one cached bar, ascending.

        Only the ``date`` column is read, keeping this cheap.
        """
        sessions: set[date] = set()
        for month in _months_between(start, end):
            path = self.path_for(ticker, interval, month)
            if not path.exists():
                continue
            df = pd.read_parquet(path, columns=[DATE_COL])
            if df.empty:
                continue
            for value in df[DATE_COL]:
                if start <= value <= end:
                    sessions.add(value)
        return sorted(sessions)

    def write_bars(
        self,
        ticker: str,
        interval: Interval,
        bars: list[dict[str, Any]],
    ) -> int:
        """Persist upstream bars, in Polygon's raw shape, into the cache.

        ``bars`` are Polygon's aggregates (``t``, ``o``, ``h``, ``l``,
        ``c``, ``v`` and the optional ``vw``/``n``); the session date,
        the bar start and the bar's close timestamp are derived here.
        The bars are partitioned by their ET month and merged into that
        month's file, replacing any bar already held with the same
        ``bar_start``.

        Returns the number of bars that were not already cached — the
        count of *new* history, not the count of rows written. A refetch
        of the same range therefore reports zero.
        """
        if not bars:
            return 0

        df = _to_frame(
            [_bar_to_row(bar, ticker, interval) for bar in bars]
        )
        # A bar fetched twice is one bar: the later one wins.
        df = df.drop_duplicates(subset=[BAR_START_COL], keep="last")
        df[_MONTH_COL] = df[DATE_COL].map(_month_of)

        added = 0
        for month, month_df in df.groupby(_MONTH_COL, sort=True):
            added += self._write_month(
                ticker, interval, month, month_df.drop(columns=[_MONTH_COL])
            )

        log.info(
            "Wrote %d intraday bar(s) for %s %s into %d monthly file(s)",
            len(df), ticker.upper(), interval, df[_MONTH_COL].nunique(),
        )
        return added

    def delete_ticker(self, ticker: str) -> int:
        """Remove every cached file for ``ticker``, across all intervals.

        Returns the number of files deleted.
        """
        ticker = normalise_symbol(ticker)
        ticker_dir = self._base_dir / ticker
        if not ticker_dir.exists():
            return 0

        removed = 0
        for path in ticker_dir.glob("*/*.parquet"):
            path.unlink()
            removed += 1

        for interval_dir in ticker_dir.iterdir():
            if interval_dir.is_dir() and not any(interval_dir.iterdir()):
                interval_dir.rmdir()
        if not any(ticker_dir.iterdir()):
            ticker_dir.rmdir()

        log.info("Deleted %d cached file(s) for %s", removed, ticker)
        return removed

    def _write_month(
        self,
        ticker: str,
        interval: Interval,
        month: str,
        new_df: pd.DataFrame,
    ) -> int:
        """Merge bars into one month's file, returning the new-bar count."""
        path = self.path_for(ticker, interval, month)
        added = 0

        # Merging reads the file and writes it back, so the file's lock
        # has to be held across both: two writers at once would each see
        # the pre-merge file and the second write would drop the first's
        # bars.
        with file_lock(path):
            if path.exists():
                existing = pd.read_parquet(path)
                known = set(existing[BAR_START_COL].tolist())
                added = len(set(new_df[BAR_START_COL].tolist()) - known)
                existing = existing[
                    ~existing[BAR_START_COL].isin(new_df[BAR_START_COL].tolist())
                ]
                combined = pd.concat([existing, new_df], ignore_index=True)
            else:
                added = len(new_df)
                combined = new_df

            combined = combined.sort_values(BAR_START_COL).reset_index(drop=True)
            combined = _to_frame(combined.to_dict(orient="records"))

            path.parent.mkdir(parents=True, exist_ok=True)
            write_parquet_atomic(combined, path)

        return added


def _bar_to_row(
    bar: dict[str, Any], ticker: str, interval: Interval
) -> dict[str, Any]:
    """Build a parquet row from upstream shape (t=ms, o/h/l/c, v).

    The parquet ``date`` column is the ET session date of the bar's
    start; ``timestamp`` is the bar's close.
    """
    bar_start = int(bar["t"])
    return {
        DATE_COL: ny_from_ts(bar_start),
        TICKER_COL: ticker.upper(),
        BAR_START_COL: bar_start,
        TIMESTAMP_COL: bar_close_ms(bar_start, interval),
        OPEN_COL: float(bar["o"]),
        HIGH_COL: float(bar["h"]),
        LOW_COL: float(bar["l"]),
        CLOSE_COL: float(bar["c"]),
        VOLUME_COL: float(bar.get("v", 0.0)),
        VWAP_COL: float(bar["vw"]) if bar.get("vw") is not None else None,
        TRADE_COUNT_COL: int(bar["n"]) if bar.get("n") is not None else None,
    }


def _to_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Build a frame with the cache's column types."""
    df = pd.DataFrame(rows, columns=COLUMNS)
    df[DATE_COL] = pd.to_datetime(df[DATE_COL]).dt.date.astype("date32[pyarrow]")
    df[TICKER_COL] = df[TICKER_COL].astype(str)
    df[BAR_START_COL] = df[BAR_START_COL].astype("int64")
    df[TIMESTAMP_COL] = df[TIMESTAMP_COL].astype("int64")
    for col in (OPEN_COL, HIGH_COL, LOW_COL, CLOSE_COL, VOLUME_COL):
        df[col] = df[col].astype("float64")
    df[VWAP_COL] = pd.array(df[VWAP_COL], dtype="Float64")
    df[TRADE_COUNT_COL] = pd.array(df[TRADE_COUNT_COL], dtype="Int64")
    return df


def _normalise_row(row: dict[str, Any]) -> dict[str, Any]:
    """Coerce missing values to None."""
    out = dict(row)
    for key in NULLABLE_COLUMNS:
        value = out.get(key)
        if value is not None and pd.isna(value):
            out[key] = None
    return out


def _row_date(row: dict[str, Any]) -> date:
    """The session date of a parquet row, as a ``date``."""
    value = row[DATE_COL]
    if hasattr(value, "date"):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value)
    return value


def _month_of(value: date) -> str:
    """The ``"YYYY-MM"`` month of a session date."""
    return f"{value.year:04d}-{value.month:02d}"


def _months_between(start: date, end: date) -> list[str]:
    """Every ``"YYYY-MM"`` month from ``start``'s to ``end``'s, ascending."""
    if end < start:
        return []
    months = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return months


def _is_month(stem: str) -> bool:
    """True for a ``"YYYY-MM"`` file stem."""
    parts = stem.split("-")
    return len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()
