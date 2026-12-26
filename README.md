# market-data-service

A small FastAPI service that:

- **Proxies ETF constituents** (SPY, QQQ, IWM) from multiple data providers
  (SSGA, iShares) behind a single, provider-agnostic REST endpoint.
- **Caches market data** (OHLCV bars) from Polygon.io on local disk
  (parquet) with a configurable cache horizon so repeated requests don't
  re-hit the upstream API. Prices are stored **raw**; splits and cash
  dividends are kept alongside them and the adjusted view is rebuilt on
  every read, so stored numbers never change.
- **Serves today's bar live** from the [Longbridge OpenAPI](https://open.longbridge.com/)
  QuoteContext — the bar is never persisted because it may still be
  forming.
- **Serves intraday bars** (`1m`, `5m`, `15m`, `30m`) next to the daily
  ones, on demand and backfilled from Polygon.io. Only the regular
  trading session is served — extended hours are dropped — and an
  intraday bar's timestamp is its *close*.

## Project layout

```
.
├── app/
│   ├── api/                       # FastAPI routers
│   │   ├── constituents.py
│   │   ├── market_calendar.py
│   │   └── market_data.py
│   ├── clients/                   # External API clients
│   │   ├── longbridge.py          # Longbridge OpenAPI wrapper (async + 30s TTL)
│   │   └── polygon.py
│   ├── config/
│   │   └── settings.py            # Settings + NY timezone helpers
│   ├── services/
│   │   ├── adjustments.py             # Split/dividend math + payload normalisers
│   │   ├── constituents_fetcher.py    # Provider dispatch + registry
│   │   ├── constituents_service.py    # Cache + fetch orchestration
│   │   ├── constituents_scheduler.py  # APScheduler trigger
│   │   ├── corporate_actions_store.py # Split/dividend parquet persistence
│   │   ├── intraday_bars_service.py   # Intraday bars: cache + Polygon + Longbridge
│   │   ├── intraday_bars_store.py     # Raw intraday OHLCV parquet persistence
│   │   ├── intervals.py               # Bar intervals (1d / 1m / 5m / 15m / 30m)
│   │   ├── market_bars_store.py       # Raw OHLCV parquet persistence
│   │   ├── market_calendar.py         # Exchange calendar (holidays / early closes)
│   │   ├── market_data_service.py     # Bar cache + Longbridge live bar
│   │   ├── reconcile_scheduler.py     # Weekly action/cache reconciliation
│   │   └── parsers/                   # Per-provider parsers
│   │       ├── ssga.py
│   │       └── ishares.py
│   └── main.py                    # FastAPI app + lifespan
├── Dockerfile                     # Single-service image (app only)
├── docker-compose.yml             # One service: market-data
├── .dockerignore
├── pyproject.toml                 # uv-managed dependencies
└── uv.lock
```

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (manages the venv + dependencies)
- (For Polygon-backed endpoints) a Polygon.io API key
- A Longbridge account with OpenAPI credentials for the live bar endpoint

## Setup

```bash
# 1. Install dependencies into .venv
uv sync

# 2. Copy and edit the env file
cp .env.example .env
# then fill in POLYGON_API_KEY and LONGBRIDGE_* credentials
```

## Run

### Option A — Local Python with uv

```bash
uv run python -m app.main
# or
uv run uvicorn app.main:app --host 0.0.0.0 --port 8001
```

The app talks to Longbridge over the public internet; nothing else to
start. ``LONGBRIDGE_REGION`` (``us`` / ``cn``) is optional and only
needed if the SDK's auto-pick is wrong for your location.

### Option B — Docker Compose (recommended)

Single container: `python:3.12-slim` with the Longbridge SDK
installed and the app layered on top; uvicorn runs as a non-root
user.

```bash
# 1. Fill in the Longbridge + Polygon credentials
cp .env.example .env
$EDITOR .env   # set LONGBRIDGE_APP_KEY, LONGBRIDGE_APP_SECRET,
               # LONGBRIDGE_ACCESS_TOKEN, POLYGON_API_KEY

# 2. Launch everything
docker compose up -d --build

# 3. Tail logs
docker compose logs -f market-data
```

The app is exposed on `localhost:3556` (host port `APP_PORT`, default
`3556`).

## Configuration

All settings come from environment variables (or a `.env` file via
`pydantic-settings`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATA_DIR` | `./data` | Root for parquet cache (`market/`, `market_intraday/`, `corporate_actions/`, `constituents/`) |
| `POLYGON_API_KEY` | _empty_ | Polygon.io API key |
| `POLYGON_BASE_URL` | `https://api.polygon.io` | Override Polygon base URL (commented in `.env.example`) |
| `MAX_CONCURRENT_FETCHES` | `32` | Symbols of a batch fetched at the same time; also sizes each service's HTTP connection pool. Lower it on a tier with a low request rate limit — Polygon's free tier allows 5 requests/minute |
| `MARKET_CALENDAR_NAME` | `XNYS` | Exchange calendar backing `/market-calendar` (aliases: `NYSE`, `NASDAQ`, `XNAS`) |
| `INTRADAY_MAX_BARS` | `50000` | How many bars one intraday request may return. A larger window is rejected with **400** before any upstream call is made |
| `LONGBRIDGE_APP_KEY` | _empty_ | Longbridge OpenAPI app key |
| `LONGBRIDGE_APP_SECRET` | _empty_ | Longbridge OpenAPI app secret |
| `LONGBRIDGE_ACCESS_TOKEN` | _empty_ | Longbridge OpenAPI legacy access token |
| `LONGBRIDGE_TIMEOUT_SECONDS` | `10` | Request timeout for the Longbridge client |
| `LONGBRIDGE_PROBE_INTERVAL_SECONDS` | `60` | How often the background `/health` probe checks the Longbridge session |
| `LONGBRIDGE_REGION` | `us` | Longbridge endpoint region: `us` or `cn` (mainland-China endpoints) |
| `LONGBRIDGE_REGION_SUFFIX` | `.US` | Suffix appended to bare tickers (e.g. `AAPL` → `AAPL.US`) |
| `APP_PORT` | `3556` | Host port the FastAPI app listens on |

All date / time-of-day logic is anchored on **America/New_York**
(`zoneinfo.ZoneInfo("America/New_York")`). Bar dates, the Longbridge
cache key, and the "today" check for backfill filtering all reason
in ET. See [`app/config/settings.py`](app/config/settings.py) for the
`ny_now`, `ny_from_ts`, and `ny_midnight_ts` helpers.

## API

The full OpenAPI doc is generated by FastAPI and is available at
`/docs` and `/redoc` once the server is running.

Responses of 500 bytes or more are gzip-compressed when the caller sends
`Accept-Encoding: gzip`; compressed responses carry `Content-Encoding: gzip`.

### `GET /health`

Readiness probe. Returns **200** only when every check passes; otherwise
**503** with `"status": "unhealthy"`.

```bash
curl -i http://localhost:3556/health
# HTTP/1.1 200 OK
# {"status":"ok","checks":{"polygon_api_key":{"ok":true},"cache_dir":{"ok":true},"longbridge":{"ok":true}}}
```

| Check | Healthy when |
| --- | --- |
| `polygon_api_key` | `POLYGON_API_KEY` is non-empty |
| `cache_dir` | `DATA_DIR` exists and accepts a write |
| `longbridge` | `LONGBRIDGE_*` credentials are configured and the background probe's last authenticated call succeeded within the last three probe intervals |

A failing check carries a `detail` string. The Longbridge probe runs at
startup and every `LONGBRIDGE_PROBE_INTERVAL_SECONDS` (default 60s), so
health polls never call Longbridge themselves.

### `GET /constituents?etf={ETF}&date={YYYY-MM-DD}` / `?etf={ETF}&from={YYYY-MM-DD}&to={YYYY-MM-DD}`

Returns the holding tickers of a supported ETF for a specific snapshot
date, or for a date range. Snapshots are stored on disk as one parquet
file per ticker under `constituents_dir` (default `./data/constituents/`)
and refreshed by `APScheduler` at 8:30 AM US/Eastern every day. If no
snapshot exists for the requested date (or no snapshots exist in the
requested range), returns **404**.

| Query param | Type | Default | Notes |
| --- | --- | --- | --- |
| `etf` | string | required | ETF ticker (`SPY`, `QQQ`, `IWM`) |
| `date` | `YYYY-MM-DD` | — | Single snapshot. Mutually exclusive with `from`/`to`. |
| `from` | `YYYY-MM-DD` | — | Range start (inclusive) |
| `to` | `YYYY-MM-DD` | today (NY) | Range end (inclusive); only valid with `from` |

A range response omits dates with no stored snapshot:

```bash
curl 'http://localhost:3556/constituents?etf=SPY&from=2026-08-10&to=2026-08-12'
```

```json
{
  "symbol": "SPY",
  "from": "2026-08-10",
  "to": "2026-08-12",
  "source": "parquet",
  "snapshots": [
    {"date": "2026-08-10", "constituents": ["NVDA", "AAPL", "..."]},
    {"date": "2026-08-12", "constituents": ["NVDA", "MSFT", "..."]}
  ]
}
```

**Parquet schema** (one row per holding per snapshot date):

| Column | Type | Notes |
| --- | --- | --- |
| `date` | `date32` | Snapshot date |
| `ticker` | `string` | The constituent's ticker |

The ETF ticker and the year are not stored as columns — they're the
path (`constituents/SPY/2026.parquet`).

| Symbol | Provider | Source |
| --- | --- | --- |
| `SPY` | SSGA | `holdings-daily-us-en-spy.xlsx` |
| `QQQ` | iShares | iShares Nasdaq-100 ETF holdings CSV |
| `IWM` | iShares | iShares Russell 2000 ETF holdings CSV |

```bash
curl 'http://localhost:3556/constituents?etf=SPY&date=2026-08-12'
```

```json
{
  "symbol": "SPY",
  "date": "2026-08-12",
  "source": "parquet",
  "constituents": ["NVDA", "AAPL", "MSFT", "..."]
}
```

Constituents snapshots are refreshed on a schedule by the in-process
job in [`app/services/constituents_scheduler.py`](app/services/constituents_scheduler.py)
(daily 8:30 AM America/New_York); there is no public refresh endpoint.

### `GET /market-data/{ticker}?from={YYYY-MM-DD}&to={YYYY-MM-DD}&interval={1d|1m|5m|15m|30m}`

Returns OHLCV bars for a ticker — **daily** bars by default, intraday
bars when `interval` names one. Historical bars
(`from..today-1`) are served from the local disk cache (parquet),
backfilled from Polygon.io on miss. **Today's bar** is fetched live
from Longbridge via `LongbridgeClient` and is **never persisted** —
it may still be forming.

Prices are stored **raw** (Polygon `adjusted=false`) and adjusted for
splits and cash dividends at read time, anchored at the issuer's last
bar. Pass `adjusted=false` to get the raw, unadjusted prices instead.
See [Price adjustment](#price-adjustment).

| Query param | Type | Default | Notes |
| --- | --- | --- | --- |
| `from` | `YYYY-MM-DD` | required | Start date (inclusive) |
| `to` | `YYYY-MM-DD` | today (NY) | End date (inclusive) |
| `interval` | `1d`, `1m`, `5m`, `15m`, `30m` | `1d` | Bar interval. An unknown value is rejected with **422** by FastAPI's query validation |
| `adjusted` | `bool` | `true` | Back-adjust split and dividend prices. `false` returns the raw series |

Each bar in the response is tagged with `source`:

- `"cache"` — historical bar from the local parquet cache.
- `"longbridge"` — today's bar from Longbridge.

**Quick example — AAPL over the last ~10 trading days:**

```bash
curl 'http://localhost:3556/market-data/AAPL?from=2026-08-10'
```

```json
{
  "ticker": "AAPL",
  "from": "2026-08-10T00:00:00Z",
  "to": "2026-08-20T00:00:00Z",
  "backfilled_bars": 0,
  "bars": [
    {"ticker": "AAPL",
     "timestamp": 1786334400000,
     "open": 306.83, "high": 308.26, "low": 304.61, "close": 308.26,
     "volume": 44812503.00883, "vwap": 307.2588, "trade_count": 925003,
     "source": "cache"},
    {"ticker": "AAPL",
     "timestamp": 1786420800000,
     "open": 307.75, "high": 309.97, "low": 302.79, "close": 304.91,
     "volume": 37476746.316505, "vwap": 305.6606, "trade_count": 762596,
     "source": "cache"},
    "...",
    {"ticker": "AAPL",
     "timestamp": 1787198400000,
     "open": 317.46, "high": 320.28, "low": 315.96, "close": 317.54,
     "volume": 266731.0, "vwap": 317.295, "trade_count": 91062,
     "source": "longbridge"}
  ],
  "interval": "1d"
}
```

**Long-range example — full July through the live session:**

```bash
curl 'http://localhost:3556/market-data/AAPL?from=2026-07-01&to=2026-08-01'
```

**Intraday example — 5-minute bars over one session:**

```bash
curl 'http://localhost:3556/market-data/AAPL?from=2026-08-10&to=2026-08-10&interval=5m'
```

```json
{
  "ticker": "AAPL",
  "from": "2026-08-10T00:00:00Z",
  "to": "2026-08-10T00:00:00Z",
  "backfilled_bars": 0,
  "bars": [
    {"ticker": "AAPL",
     "timestamp": 1786368900000,
     "open": 306.90, "high": 307.14, "low": 306.71, "close": 307.02,
     "volume": 128344.5, "vwap": 306.98, "trade_count": 1421,
     "source": "cache"},
    {"ticker": "AAPL",
     "timestamp": 1786369200000,
     "open": 307.02, "high": 307.33, "low": 306.90, "close": 307.21,
     "volume": 96412.0, "vwap": 307.08, "trade_count": 1104,
     "source": "cache"},
    "...",
    {"ticker": "AAPL",
     "timestamp": 1786392000000,
     "open": 308.11, "high": 308.26, "low": 307.94, "close": 308.26,
     "volume": 88410.0, "vwap": 308.10, "trade_count": 903,
     "source": "cache"}
  ],
  "interval": "5m"
}
```

**Notes:**

- A 502 response with body `Longbridge upstream error: ...` means the
  Longbridge QuoteContext call failed (e.g. no quote permission, rate
  limit hit, network error). Historical bars from the cache are
  unaffected; you'll get them but the response for today's bar will
  be missing.
- `backfilled_bars` reports how many **new** bars of the requested
  interval were persisted to the cache during this request — bars that
  were not already cached, not bars that were fetched. An intraday
  request also backfills a short lookback before the window to size
  adjustments, and those bars are counted too; daily bars fetched to
  resolve symbol eras are not. A request that finds the cache warm
  reports `0`.
- `segments` lists the issuers' runs of bars the requested window
  reaches into, `served_segment` is the one the bars belong to, and
  `truncated` is `true` when the window reaches into more than one
  segment. See [Symbol eras](#symbol-eras).
- "Today" is the **America/New_York** calendar date. At 00:00 UTC the
  US market is only 8 PM old, so the service still treats the prior
  US session as "today".

**Intraday requests** (`interval` other than `1d`):

- **Regular hours only.** Only the regular trading session is served:
  09:30–16:00 ET, ending at 13:00 ET on an early close. Extended-hours
  bars — pre-market and after-hours — are dropped before they are
  cached.
- **A bar's timestamp is its close.** An intraday bar's `timestamp` is
  the bar's *close* time, not its start: the first 5-minute bar of a
  session closes at 09:35 ET. Daily bars are the same idea taken to the
  day — their timestamp is NY midnight.
- **Today's bars are never persisted.** Settled history comes from
  Polygon and is cached; the current session comes from Longbridge and
  is served live.
- **Bar cap.** One request may return at most `INTRADAY_MAX_BARS` bars
  (default 50,000). A window over the cap is rejected with **400**
  before any upstream call is made. What that buys, per interval:

  | Interval | Bars / regular session | Bars / early close | Sessions within the cap | ≈ reach |
  | --- | --- | --- | --- | --- |
  | `1m` | 390 | 210 | ~128 | ~6 months |
  | `5m` | 78 | 42 | ~641 | ~2.5 years |
  | `15m` | 26 | 14 | ~1,923 | ~7.6 years |
  | `30m` | 13 | 7 | ~3,846 | ~15 years |

  Ten years of 1-minute bars is roughly a million bars, so it cannot be
  one response: read a long 1m range as consecutive windows.
- **`segments[].bars` counts daily bars.** The segment boundaries and
  their counts come from the *daily* cache, so an intraday response
  reports the same daily counts as the daily one — they are not the
  number of intraday bars in the segment.
- `interval` names the interval the bars came in at. It is `"1d"` when
  the payload does not name one.
- `from` and `to` are calendar-day markers, RFC3339 at UTC midnight
  (`2026-08-10T00:00:00Z`): they identify the day, they are not
  instants.

### `POST /market-data/batch`

Returns OHLCV bars for **many symbols in one request** — the same
data as `GET /market-data/{ticker}`, for a list of tickers. Use it
instead of looping over the single-symbol endpoint: one HTTP round trip
instead of one per symbol.

| Body field | Type | Default | Notes |
| --- | --- | --- | --- |
| `symbols` | `[]string` | required | Ticker symbols, e.g. `["AAPL", "MSFT"]`. Duplicates are collapsed. |
| `from` | `YYYY-MM-DD` | required | Start date (inclusive) |
| `to` | `YYYY-MM-DD` | today (NY) | End date (inclusive) |
| `interval` | `1d`, `1m`, `5m`, `15m`, `30m` | `1d` | Bar interval. An unknown value is rejected with **422** by FastAPI's body validation. Omit it for daily bars. |
| `adjusted` | `bool` | `true` | Back-adjust split and dividend prices. `false` returns the raw series |

```bash
curl -X POST 'http://localhost:3556/market-data/batch' \
  -H 'Content-Type: application/json' \
  -d '{"symbols": ["AAPL", "MSFT"], "from": "2026-08-10", "to": "2026-08-20", "interval": "5m"}'
```

```json
{
  "results": [
    {"ticker": "AAPL", "from": "2026-08-10T00:00:00Z", "to": "2026-08-20T00:00:00Z",
     "backfilled_bars": 0, "bars": [{"ticker": "AAPL", "...": "..."}],
     "interval": "5m"},
    {"ticker": "MSFT", "from": "2026-08-10T00:00:00Z", "to": "2026-08-20T00:00:00Z",
     "backfilled_bars": 0, "bars": [{"ticker": "MSFT", "...": "..."}],
     "interval": "5m"}
  ],
  "errors": []
}
```

The symbols are fetched **independently**: one symbol failing upstream
does not fail the request. It is reported in `errors` instead, with the
status the single-symbol endpoint would have returned:

```json
{
  "results": [{"ticker": "AAPL", "...": "..."}],
  "errors": [{"ticker": "BAD!!", "status_code": 502, "detail": "Polygon upstream error: ..."}]
}
```

`results` and `errors` together account for every requested symbol.
A malformed symbol is reported in `errors` with `status_code` 400
before any upstream call is made.

The bar cap is enforced per symbol: a symbol whose window is over the
cap is reported in `errors` with `status_code` 400, not as a failed
request.

### `GET /market-calendar?date={YYYY-MM-DD}`

Returns the market session status for a single **US/Eastern calendar
date**: whether the exchange traded, whether the date was a market
holiday, whether the session was shortened, and when it opened and
closed.

The calendar comes from the [`exchange_calendars`](https://pypi.org/project/exchange-calendars/)
package (`XNYS` by default — `NYSE`, `NASDAQ` and `XNAS` are aliases for
it), so the answers come from an offline rules engine — no API call, no
network, no cache to warm. Holidays observed on the nearest weekday,
early closes and ad-hoc closures (days of mourning, weather closures) are
all modelled.

```bash
curl 'http://localhost:3556/market-calendar?date=2026-11-27'
```

```json
{
  "date": "2026-11-27T00:00:00Z",
  "status": "early_close",
  "is_trading_day": true,
  "is_holiday": false,
  "is_early_close": true,
  "open": "2026-11-27T09:30:00-05:00",
  "close": "2026-11-27T13:00:00-05:00"
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `date` | string | The calendar date as a UTC-midnight RFC3339 marker (`2026-11-27T00:00:00Z`) |
| `status` | string | `regular`, `early_close`, `holiday` or `weekend` |
| `is_trading_day` | bool | True when the exchange held a session |
| `is_holiday` | bool | True for a market holiday |
| `is_early_close` | bool | True when the session was shortened |
| `open` | string \| null | Session open, RFC3339 with the US/Eastern offset |
| `close` | string \| null | Session close, RFC3339 with the US/Eastern offset |

**Invariants:**

- `is_trading_day` is true exactly when `status` is `regular` or
  `early_close`.
- `is_early_close` implies `is_trading_day`.
- `is_holiday` means **a weekday on which the exchange did not trade**. A
  weekend is not a holiday: both are non-trading days, but only a
  weekday closure is a holiday.
- `open` / `close` are non-null exactly when the exchange held a session.

**Notes:**

- `status` describes the **session**, not the clock. At 00:05 ET on a
  trading day the response is `regular` with that day's scheduled
  session times — the endpoint never reports "the market is open right
  now".
- `date` is a **calendar-day marker, not an instant**. `"2026-11-27T00:00:00Z"`
  is the previous evening in US/Eastern; the `open` / `close` fields are
  the real instants and carry the Eastern offset.
- A regular session runs 09:30–16:00 ET; an early close ends at 13:00 ET.
- A date outside the supported range (roughly 25 years back to 5 years
  forward, and **rolling** — it advances with wall-clock time) returns
  **400** with the supported range in `detail`. A malformed date returns
  **422** from FastAPI's query validation.

### SDKs

Both SDKs take the interval as an argument and report the served one on
the response (`BarsResponse.interval`, defaulting to `"1d"` when the
server does not name one). Both also accept an adjustment option: the
adjusted view is the default, and setting it explicitly requests the raw
series.

**Python** — `interval` is keyword-only and defaults to `"1d"`;
`adjusted` defaults to `True`:

```python
bars = await client.get_bars(
    "AAPL",
    from_=date(2026, 8, 10),
    to=date(2026, 8, 20),
    interval="5m",
)
batch = await client.get_bars_batch(
    ["AAPL", "MSFT"],
    from_=date(2026, 8, 10),
    to=date(2026, 8, 20),
    interval="5m",
)
raw = await client.get_bars(
    "AAPL",
    from_=date(2026, 8, 10),
    to=date(2026, 8, 20),
    adjusted=False,
)
```

**Go** — the interval lives on `GetBarsWithInterval` and
`GetBarsBatchWithInterval`; other combinations (such as unadjusted bars)
use `GetBarsWithOptions` and `GetBarsBatchWithOptions` with a
`BarsOptions` struct:

```go
bars, err := client.GetBarsWithInterval(ctx, "AAPL", from, to, "5m")
batch, err := client.GetBarsBatchWithInterval(ctx, []string{"AAPL", "MSFT"}, from, to, "5m")
raw, err := client.GetBarsWithOptions(ctx, "AAPL", from, to, marketdata.BarsOptions{
    Unadjusted: true,
})
```

`GetBars` and `GetBarsBatch` keep their existing signatures and send no
interval or `adjusted` parameter: those signatures are fixed by an
external consumer that declares a `MarketSource` interface, so they
could not take them.

The defaults are left out of the request in both SDKs, so a daily,
adjusted request is byte-identical to one made before intervals existed.

**Timeout.** The Python SDK's default timeout is 10 seconds. A cold
intraday request at the bar cap can take several seconds — long enough
to outlast it — so **retry on timeout**; the second request is served
from the cache the first one warmed.

## Price adjustment

Three stores are kept side by side:

- `data/market/` — raw OHLCV bars, one parquet file per ticker per year.
- `data/market_intraday/` — raw intraday OHLCV bars, one parquet file per
  ticker, per interval, per **month**:
  `data/market_intraday/<TICKER>/<INTERVAL>/<YYYY-MM>.parquet`
  (e.g. `data/market_intraday/AAPL/5m/2026-08.parquet`). It is a separate
  root from the daily cache, so the daily cache's `.price_basis` wipe
  logic is untouched. **Today's bars are never persisted** — the current
  session is served live from Longbridge.
- `data/corporate_actions/` — one parquet file per ticker holding split
  (`split_from`, `split_to`) and cash-dividend records.

No store is rewritten when an action is discovered: reconciliation
only *adds or replaces* individual records, so a partial upstream
response can never destroy cached history. The adjusted view is rebuilt
on each request:

- **Splits** scale prices by `split_from / split_to` and volume by the
  inverse, for every bar strictly before the execution date.
- **Cash dividends** scale prices (not volume) by `1 - D / P_prev`, for
  every bar strictly before the ex-dividend date. `D` is Polygon's
  `split_adjusted_cash_amount`; `P_prev` is the previous close in
  split-adjusted basis. Each dividend is sized independently, so the
  adjusted series stays consistent with the true total return.

Intraday bars follow the same rules: they are stored raw and adjusted
on read, the same way the daily ones are.

**Unadjusted series.** Both endpoints accept `adjusted=false` (query
parameter on `GET /market-data/{ticker}`, body field on
`POST /market-data/batch`) to return the raw prices and volumes as stored
— splits and dividends are not applied. This works for daily and
intraday bars alike. Symbol-era resolution still applies: only one
issuer's run is served, since a reused ticker is a different security,
not an adjustment.

The series is anchored at the **_issuer's last bar_**, not at the end of the
requested window, so a bar's price is a function of the data and not of the
request that asked for it: a consumer that reads a symbol in several
windows gets the same price for the same date in every one of them, and
can stitch the windows back together.

### Symbol eras

A ticker symbol gets reused: the upstream keeps each issuer's history
under the symbol it traded with, so one symbol can cover two companies —
`MON` was Monsanto, then a different issuer. The cache therefore holds
**segments**, one issuer's run of bars, separated by symbol-era
boundaries.

Only the records of the issuer being served are applied to its bars. A
split recorded for the issuer that later took the symbol over means
nothing to the earlier issuer's prices, and a dividend's cash is brought
back into the served issuer's share basis before it is sized against the
prior close — the stored cash is Polygon's `split_adjusted_cash_amount`,
which is expressed in _today's_ basis.

A request that reaches into more than one segment is served the segment
that holds its end date, and the response says so:

```json
"segments": [{"start": "2021-03-16T00:00:00Z", "end": "2022-12-23T00:00:00Z", "bars": 172}],
"served_segment": {"start": "2021-03-16T00:00:00Z", "end": "2022-12-23T00:00:00Z", "bars": 172},
"truncated": true
```

`truncated` is `true` when the requested window reaches into more than one
segment, so the bars of the other segments are withheld: they are a
different security, and serving them together would make the seam look
like a market move that never happened.

A segment's `bars` is a count of **daily** bars: the segments come from
the daily cache, so an intraday request reports the same daily counts.

A gap inside the cached history — two disjoint spans rather than one
continuous range — is checked with the upstream, which is asked for the
span covering every gap it has not been asked about yet. Whatever comes
back is written, so a gap the upstream has data for is repaired.

A gap the upstream has *no* data for is a symbol-era boundary, but only
when it is long (30 sessions or more). A symbol changes hands only after
the symbol has been unused for a while, which is what a long gap means.
An illiquid issuer misses sessions all the time, and those short gaps are
the same issuer, still trading thinly — they stay inside one segment.
Boundaries are confirmed once per ticker per 5 minutes.

A weekly in-process job
([`reconcile_scheduler.py`](app/services/reconcile_scheduler.py)) runs
every Saturday at 12:00 PM America/New_York and, per cached ticker,
merges newly published actions and fills any trading days missing after
the newest cached bar. `backfill_yesterday` also refreshes the trailing
30 days of actions on each normal backfill.

Corporate actions are re-synced on every read (throttled to once per
ticker per 5 minutes), so a newly declared split or dividend is picked up
without waiting for the weekly job.

`data/market/.price_basis` records the basis version; the first start
after an upgrade from split-adjusted storage wipes the old cache once.

## Adding a new ETF

1. If the provider is new, add a parser under
   `app/services/parsers/<provider>.py` exposing
   `parse(content: bytes) -> list[dict]`. Each parser must return
   `{"ticker", "name", "weight}` dicts.
2. Register the parser in `PROVIDER_PARSERS` in
   [`app/services/constituents_fetcher.py`](app/services/constituents_fetcher.py).
3. Add a registry entry to `ETF_REGISTRY` with `provider` and `link`.

No other code changes are needed — the service auto-derives its
`SUPPORTED_SYMBOLS` set from the registry.

## License

MIT (or whatever your repo says — update as appropriate).
