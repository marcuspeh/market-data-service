from datetime import date

from fastapi import APIRouter, HTTPException, Path, Query, Request

from app.clients.longbridge import LongbridgeError
from app.clients.polygon import PolygonError
from app.config.settings import Settings
from app.logging_setup import client
from app.services.intervals import Interval
from app.services.intraday_bars_service import IntradayBarsService
from app.services.market_data_service import MarketDataService
from app.symbols import normalise_symbol

from app.api.schemas import (
    BarsResponseOut,
    BatchBarsRequestIn,
    BatchBarsResponseOut,
    SymbolErrorOut,
    build_bars_response,
)

router = APIRouter()
log = client()


def _services(
    request: Request,
) -> tuple[MarketDataService | None, IntradayBarsService | None]:
    """The shared services built by the app lifespan."""
    state = request.app.state
    return (
        getattr(state, "market_data_service", None),
        getattr(state, "intraday_bars_service", None),
    )


def _normalise_symbols(
    symbols: list[str],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Uppercase and de-duplicate the valid symbols, keeping request order.

    Returns the valid symbols and the ``(raw, detail)`` pairs of the
    entries that failed validation. A malformed symbol is reported on
    its own, like any other per-symbol failure, rather than failing the
    whole batch.
    """
    seen: set[str] = set()
    out: list[str] = []
    invalid: list[tuple[str, str]] = []
    for raw in symbols:
        if not raw.strip():
            continue
        try:
            symbol = normalise_symbol(raw)
        except ValueError as e:
            invalid.append((raw, str(e)))
            continue
        if symbol in seen:
            continue
        seen.add(symbol)
        out.append(symbol)
    return out, invalid


def _error_status(exc: Exception) -> int:
    """HTTP status a per-symbol failure maps to."""
    if isinstance(exc, ValueError):
        return 400
    if isinstance(exc, (PolygonError, LongbridgeError)):
        return 502
    return 500


@router.get("/market-data/{ticker}", response_model=BarsResponseOut)
async def get_market_data(
    request: Request,
    ticker: str = Path(..., description="Stock / ETF ticker symbol, e.g. AAPL"),
    from_: date = Query(
        ..., alias="from", description="Start date inclusive (YYYY-MM-DD)"
    ),
    to: date | None = Query(
        None, description="End date inclusive (YYYY-MM-DD). Defaults to today."
    ),
    interval: Interval = Query(
        Interval.DAY,
        description=(
            "Bar interval: '1d' (daily), or '1m' / '5m' / '15m' / '30m' "
            "for intraday bars."
        ),
    ),
    adjusted: bool = Query(
        True,
        description=(
            "Back-adjust split and dividend prices. Set to false for the "
            "raw, unadjusted series."
        ),
    ),
):
    if to is None:
        # "Today" is the US/Eastern calendar date, matching every other
        # date decision the service makes.
        to = Settings.now_ny_date()

    try:
        ticker = normalise_symbol(ticker)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    service, intraday_service = _services(request)

    try:
        if interval is Interval.DAY:
            result = await service.get_bars(
                ticker=ticker,
                start=from_,
                end=to,
                adjusted=adjusted,
            )
        else:
            result = await intraday_service.get_bars(
                ticker=ticker,
                start=from_,
                end=to,
                interval=interval,
                adjusted=adjusted,
            )
        return build_bars_response(result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PolygonError as e:
        log.error("Polygon error for %s: %s", ticker, e)
        raise HTTPException(status_code=502, detail=f"Polygon upstream error: {e}")
    except LongbridgeError as e:
        log.error("Longbridge error for %s: %s", ticker, e)
        raise HTTPException(status_code=502, detail=f"Longbridge upstream error: {e}")
    except Exception as e:  # noqa: BLE001 — defensive top-level
        log.error("Unexpected error retrieving market data for %s: %s", ticker, e)
        raise HTTPException(
            status_code=500, detail=f"Failed to retrieve market data: {e}"
        )


@router.post("/market-data/batch", response_model=BatchBarsResponseOut)
async def get_market_data_batch(request: Request, payload: BatchBarsRequestIn):
    """Return bars for several symbols in one request.

    The symbols are fetched independently: a symbol that fails upstream
    is reported in ``errors`` instead of failing the whole batch.
    """
    from_ = payload.from_
    to = payload.to if payload.to is not None else Settings.now_ny_date()

    if to < from_:
        raise HTTPException(status_code=400, detail="'to' must be on or after 'from'")

    symbols, invalid = _normalise_symbols(payload.symbols)
    if not symbols and not invalid:
        raise HTTPException(status_code=400, detail="No valid symbols supplied")

    service, intraday_service = _services(request)
    log.info("Batch request for %d symbol(s)", len(symbols))
    errors = [
        SymbolErrorOut(ticker=ticker, status_code=400, detail=detail)
        for ticker, detail in invalid
    ]
    if symbols:
        if payload.interval is Interval.DAY:
            outcome = await service.get_bars_batch(
                symbols, from_, to, adjusted=payload.adjusted
            )
        else:
            outcome = await intraday_service.get_bars_batch(
                symbols, from_, to, payload.interval, adjusted=payload.adjusted
            )
    else:
        outcome = {"results": [], "errors": []}

    for item in outcome["errors"]:
        exc = item["error"]
        log.error("Batch fetch failed for %s: %s", item["ticker"], exc)
        errors.append(
            SymbolErrorOut(
                ticker=item["ticker"],
                status_code=_error_status(exc),
                detail=str(exc),
            )
        )

    return BatchBarsResponseOut(
        results=[build_bars_response(r) for r in outcome["results"]],
        errors=errors,
    )