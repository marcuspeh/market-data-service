# market-data-service Python SDK

Async-first client for the `market-data-service` proxy. Mirrors the
routers exposed by the FastAPI app:

- `GET /constituents?etf={ETF}&date={YYYY-MM-DD}`
- `GET /constituents?etf={ETF}&from={YYYY-MM-DD}&to={YYYY-MM-DD}`
- `GET /market-data/{ticker}?from={YYYY-MM-DD}&to={YYYY-MM-DD}&interval={1d|1m|5m|15m|30m}&adjusted={true|false}`
- `POST /market-data/batch`
- `GET /market-calendar?date={YYYY-MM-DD}`

## Install

From this repo (no PyPI release yet):

```bash
# pip
pip install "market-data-service-sdk @ git+https://github.com/marcuspeh/market-data-service.git@main#subdirectory=sdk/python"

# uv
uv add "market-data-service-sdk @ git+https://github.com/marcuspeh/market-data-service.git@main#subdirectory=sdk/python"
```

Pin to a tag or commit SHA for reproducibility:

```bash
uv add "market-data-service-sdk @ git+https://github.com/marcuspeh/market-data-service.git@v0.1.0#subdirectory=sdk/python"
```

## Quick start

```python
import asyncio
from datetime import date
from market_data_service_sdk import (
    MarketDataClient,
    ConstituentsNotFoundError,
)

async def main():
    async with MarketDataClient(base_url="http://localhost:3556") as client:
        snapshot = await client.get_constituents("SPY", date(2026, 8, 12))
        print(snapshot.symbol, snapshot.constituents[:5])

        history = await client.get_constituents_range(
            "SPY", from_=date(2026, 8, 10), to=date(2026, 8, 12)
        )
        for snap in history.snapshots:
            print(snap.date, len(snap.constituents))

        bars = await client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
        )
        for bar in bars.bars:
            print(bar.timestamp_utc, bar.close, bar.source)

        # Intraday bars: pass the keyword-only interval ("1d", "1m",
        # "5m", "15m", "30m"). Works on get_bars and get_bars_batch.
        intraday = await client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 10),
            interval="5m",
        )
        print(intraday.interval, len(intraday.bars))

        # Raw, unadjusted prices: pass adjusted=False (default is True).
        raw = await client.get_bars(
            "AAPL",
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
            adjusted=False,
        )
        print(raw.bars[0].close)

        # Many symbols in one request — one HTTP call instead of one per symbol.
        batch = await client.get_bars_batch(
            ["AAPL", "MSFT"],
            from_=date(2026, 8, 10),
            to=date(2026, 8, 20),
        )
        for result in batch.results:
            print(result.ticker, len(result.bars))
        for error in batch.errors:
            print("failed:", error.ticker, error.detail)

        # Was 2026-11-27 a market holiday or a shortened session?
        session = await client.get_market_calendar(date(2026, 11, 27))
        print(session.status, session.is_early_close, session.close)

asyncio.run(main())
```

A synchronous wrapper, `SyncMarketDataClient`, is also exported for
non-async callers.

## Compression

The client sends `Accept-Encoding: gzip` by default and transparently
decodes compressed responses via `httpx`. No configuration is needed.

## Errors

- `ConstituentsNotFoundError` — no snapshot for `(etf, date)` (HTTP 404).
- `ConstituentsRangeNotFoundError` — no snapshots anywhere in the requested
  range (HTTP 404). Dates missing inside a range are simply omitted.
- `MarketDataServiceError` — network failure, non-2xx response, malformed body.

## Run the tests

```bash
uv sync --extra test
uv run pytest
```
