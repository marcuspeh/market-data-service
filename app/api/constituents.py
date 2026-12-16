from datetime import date

from fastapi import APIRouter, HTTPException, Query

from app.config.settings import Settings
from app.logging_setup import client
from app.services.constituents_service import (
    ConstituentsService,
    SnapshotNotFoundError,
    SnapshotRangeNotFoundError,
    UnsupportedSymbolError,
)

router = APIRouter()
log = client()
_service = ConstituentsService()


@router.get("/constituents")
async def get_constituents(
    etf: str = Query(..., description="The ETF ticker symbol (e.g. SPY)"),
    date_: date | None = Query(
        None,
        alias="date",
        description=(
            "The snapshot date (YYYY-MM-DD). Mutually exclusive with "
            "'from'/'to'."
        ),
    ),
    from_: date | None = Query(
        None,
        alias="from",
        description=(
            "Start of the snapshot date range, inclusive (YYYY-MM-DD). "
            "Use with 'to' instead of 'date'."
        ),
    ),
    to: date | None = Query(
        None,
        description=(
            "End of the snapshot date range, inclusive (YYYY-MM-DD). "
            "Defaults to today (NY) when 'from' is given."
        ),
    ),
):
    """Return the constituents of a supported ETF for a snapshot date or
    for a closed date range.

    A single date returns one snapshot; ``from``/``to`` returns every
    stored snapshot in the window, omitting dates with no snapshot.
    Snapshots are populated by the APScheduler-driven daily refresh
    (see :mod:`app.services.constituents_scheduler`) — upstream providers
    only serve current-day data, so there's no ad-hoc refresh endpoint.
    Returns **404** if no snapshot exists for the requested date (or no
    snapshots exist anywhere in the requested range).
    """
    if date_ is not None and (from_ is not None or to is not None):
        raise HTTPException(
            status_code=400,
            detail="'date' cannot be combined with 'from'/'to'",
        )
    if date_ is None and from_ is None:
        if to is not None:
            raise HTTPException(
                status_code=400, detail="'from' is required when 'to' is given"
            )
        raise HTTPException(
            status_code=400, detail="Either 'date' or 'from' is required"
        )

    if date_ is None:
        assert from_ is not None
        if to is None:
            to = Settings.now_ny_date()
        if to < from_:
            raise HTTPException(
                status_code=400, detail="'to' must be on or after 'from'"
            )

    try:
        if date_ is not None:
            return _service.get_constituents(etf, date_)
        return _service.get_constituents_range(etf, from_, to)
    except UnsupportedSymbolError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (SnapshotNotFoundError, SnapshotRangeNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        log.error(
            "Error retrieving constituents for %s (%s): %s",
            etf, date_ or (from_, to), e,
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to retrieve constituents: {e}",
        )
