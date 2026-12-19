# market-data-service Go SDK

HTTP client for the `market-data-service` proxy. Mirrors the routers
exposed by the FastAPI app:

- `GET /constituents?etf={ETF}&date={YYYY-MM-DD}`
- `GET /constituents?etf={ETF}&from={YYYY-MM-DD}&to={YYYY-MM-DD}`
- `GET /market-data/{ticker}?from={YYYY-MM-DD}&to={YYYY-MM-DD}&interval={1d|1m|5m|15m|30m}&adjusted={true|false}`
- `POST /market-data/batch`
- `GET /market-calendar?date={YYYY-MM-DD}`

## Install

```bash
go get github.com/marcuspeh/market-data-service/sdk/go
```

## Quick start

```go
package main

import (
	"context"
	"log"
	"time"

	marketdata "github.com/marcuspeh/market-data-service/sdk/go"
)

func main() {
	ctx := context.Background()

	client := marketdata.NewClient("http://localhost:3556")

	constituents, err := client.GetConstituents(ctx, "SPY", time.Date(2026, 8, 12, 0, 0, 0, 0, time.UTC))
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("%s on %s: %d holdings", constituents.Symbol, constituents.Date, len(constituents.Constituents))

	history, err := client.GetConstituentsRange(ctx, "SPY",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 12, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		log.Fatal(err)
	}
	for _, snap := range history.Snapshots {
		log.Printf("%s: %d holdings", snap.Date, len(snap.Constituents))
	}

	bars, err := client.GetBars(ctx, "AAPL",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 20, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		log.Fatal(err)
	}
	if bars.Truncated {
		// The window reaches into more than one issuer's history; only
		// the served segment's bars are returned.
		log.Printf("%s spans %d segments", bars.Ticker, len(bars.Segments))
		if served := bars.ServedSegment; served != nil {
			log.Printf("serving %s..%s", served.StartDateOnly(), served.EndDateOnly())
		}
	}
	for _, b := range bars.Bars {
		// A bar has no Date field — its identity is the timestamp, which
		// for a daily bar is NY midnight.
		day := time.UnixMilli(b.Timestamp).UTC().Format("2006-01-02")
		log.Printf("%s %s close=%.2f source=%s", b.Ticker, day, b.Close, b.Source)
	}

	// Intraday bars use GetBarsWithInterval (and GetBarsBatchWithInterval
	// for batches). The interval is "1d", "1m", "5m", "15m" or "30m".
	intraday, err := client.GetBarsWithInterval(ctx, "AAPL",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		"5m",
	)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("%s 5m bars: %d", intraday.Ticker, len(intraday.Bars))

	// Raw, unadjusted prices: set Unadjusted on BarsOptions.
	raw, err := client.GetBarsWithOptions(ctx, "AAPL",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 20, 0, 0, 0, 0, time.UTC),
		marketdata.BarsOptions{Unadjusted: true},
	)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("%s raw bars: %d", raw.Ticker, len(raw.Bars))

	// Many symbols in one request — one HTTP call instead of one per symbol.
	batch, err := client.GetBarsBatch(ctx, []string{"AAPL", "MSFT"},
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 20, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		log.Fatal(err)
	}
	for _, e := range batch.Errors {
		log.Printf("%s failed: %s", e.Ticker, e.Detail)
	}
	for _, r := range batch.Results {
		log.Printf("%s: %d bars", r.Ticker, len(r.Bars))
	}

	// Was 2026-11-27 a market holiday or a shortened session?
	session, err := client.GetMarketCalendar(ctx, time.Date(2026, 11, 27, 0, 0, 0, 0, time.UTC))
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("%s status=%s earlyClose=%v", session.DateOnly(), session.Status, session.IsEarlyClose)
}
```

`NewClient("")` (or `NewClient("http://localhost:3556")`) targets the
local default. Point it at another host by passing a base URL.

## Date handling

`GetConstituents`, `GetBars` and `GetMarketCalendar` take `time.Time`
arguments; the SDK formats them as `YYYY-MM-DD` (calendar day) before
sending. Pass any `time.Time` in any zone — only the date component
matters on the wire.

`GetBars(ctx, ticker, from, to.Time)` — pass the zero `time.Time{}` for
`to` to omit the upper bound and let the proxy default to today (NY).
`GetBarsBatch` takes the same window for a list of symbols.
`GetBarsWithInterval` and `GetBarsBatchWithInterval` take the same
arguments plus an `interval` string; the original methods always send
no interval, so the proxy serves daily bars.

Response dates come back as **strings**, not `time.Time`: the proxy
emits RFC3339, but the SDK leaves them as-is so the exact wire value is
visible.

## Response types

```go
type ConstituentResponse struct {
	Symbol       string
	Date         string
	Constituents []string
	Source       string
}

type BarsResponse struct {
	Ticker         string
	From           string
	To             string
	BackfilledBars int
	Bars           []Bar
	Segments       []Segment
	ServedSegment  *Segment
	Truncated      bool
	Interval       string // "1d", "1m", "5m", "15m", "30m"
}

type Segment struct {
	Start string
	End   string
	Bars  int
}

type BatchBarsResponse struct {
	Results []BarsResponse
	Errors  []SymbolError
}

type SymbolError struct {
	Ticker     string
	StatusCode int
	Detail     string
}

type Bar struct {
	Ticker     string
	Timestamp  int64   // epoch milliseconds (Nasdaq calendar day, NY tz)
	Open       float64
	High       float64
	Low        float64
	Close      float64
	Volume     float64
	VWAP       *float64
	TradeCount *int
	Source     string // "cache" or "longbridge"
}

type MarketCalendarResponse struct {
	Date         string  // UTC-midnight RFC3339 marker
	Status       string  // "regular", "early_close", "holiday", "weekend"
	IsTradingDay bool
	IsHoliday    bool
	IsEarlyClose bool
	Open         *string // RFC3339 with the US/Eastern offset; nil if no session
	Close        *string // RFC3339 with the US/Eastern offset; nil if no session
}
```

`Bar.VWAP` and `Bar.TradeCount` are pointers so the zero value (`nil`)
distinguishes "absent" from 0. `MarketCalendarResponse.Open` and
`.Close` are pointers for the same reason — `nil` means "the exchange
did not hold a session that day". `BarsResponse.ServedSegment` is a
pointer for the same reason: `nil` means the response names no segment.

`MarketCalendarResponse.Date` is a UTC-midnight marker
(`"2026-11-27T00:00:00Z"`), not an instant: parsed as a `time.Time` and
formatted in US/Eastern it gives the previous evening. Use
`DateOnly()` to get the day the endpoint actually answered for.

## Symbol eras

A ticker symbol gets reused: `MON` was one company and is now another,
and the upstream keeps each issuer's history under the symbol it traded
with. One symbol's history can therefore cover two companies.

The proxy serves **one issuer's run of bars at a time** and says so:

- `Segments` — the issuers' runs the requested window reaches into
- `ServedSegment` — the run the returned `Bars` belong to
- `Truncated` — `true` when the window reaches into more than one run

The bars of the other runs are withheld: they are a different security,
and splicing them into one series reads as a market move that never
happened. A consumer that stitches chunks together should check
`Truncated` and treat a chunk boundary as a place where the price can
step.

`Segment.Start` and `.End` are UTC-midnight RFC3339 markers, not
instants — use `StartDateOnly()` and `EndDateOnly()` for the calendar
days the run covers.

## Compression

The client uses Go's default HTTP transport, which sends
`Accept-Encoding: gzip` and transparently decodes compressed responses.
No configuration is needed.

## Error handling

All methods return a plain `error`. The most common cases:

- **400** — unsupported ETF symbol, a market-calendar date outside the
  supported range, or invalid query parameters (e.g. `to` before `from`).
  The proxy's `detail` field is included in the error message.
- **404** — no constituents snapshot for the requested `(symbol, date)`,
  or no snapshots anywhere in the requested range. Dates missing inside a
  range are omitted from `Snapshots`.
- **5xx / network failure** — wrapped with the upstream `detail` if
  available, or the raw status code otherwise.

Inspect with `errors.Is` / `errors.As` as appropriate, or just log the
string.
