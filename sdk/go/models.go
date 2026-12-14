package marketdata

// ConstituentResponse matches the JSON shape returned by the
// market-data-service `/constituents` endpoint.
type ConstituentResponse struct {
	Symbol       string   `json:"symbol"`
	Date         string   `json:"date"`
	Constituents []string `json:"constituents"`
	Source       string   `json:"source"`
}

// ConstituentSnapshot is one snapshot's holdings inside a requested
// date range.
type ConstituentSnapshot struct {
	Date         string   `json:"date"`
	Constituents []string `json:"constituents"`
}

// ConstituentRangeResponse matches the JSON shape returned by the
// market-data-service `/constituents` endpoint for a `from`/`to` range.
// Dates with no stored snapshot in the range are omitted from Snapshots.
type ConstituentRangeResponse struct {
	Symbol    string                `json:"symbol"`
	From      string                `json:"from"`
	To        string                `json:"to"`
	Snapshots []ConstituentSnapshot `json:"snapshots"`
	Source    string                `json:"source"`
}

// MarketCalendarResponse matches the JSON shape returned by the
// market-data-service `/market-calendar` endpoint.
//
// Invariants relied on by callers:
//   - IsTradingDay is true exactly when Status is "regular" or
//     "early_close".
//   - IsEarlyClose implies IsTradingDay.
//   - IsHoliday means "a weekday on which the exchange did not trade" —
//     a weekend is not a holiday.
//   - Open and Close are set exactly when the exchange held a session.
//
// Open and Close are pointers so the zero value (nil) distinguishes
// "no session" from an empty string.
type MarketCalendarResponse struct {
	Date         string  `json:"date"`
	Status       string  `json:"status"`
	IsTradingDay bool    `json:"is_trading_day"`
	IsHoliday    bool    `json:"is_holiday"`
	IsEarlyClose bool    `json:"is_early_close"`
	Open         *string `json:"open"`
	Close        *string `json:"close"`
}

// DateOnly returns the calendar day encoded in Date, in YYYY-MM-DD form.
//
// Date is a UTC-midnight marker ("2026-11-27T00:00:00Z"), not an
// instant: parsed as a time.Time and formatted in US/Eastern it yields
// the previous evening. Use this when you want the day the endpoint
// actually answered for.
func (r *MarketCalendarResponse) DateOnly() string {
	if len(r.Date) >= 10 {
		return r.Date[:10]
	}
	return r.Date
}

// Segment is one issuer's run of bars within a symbol's history.
//
// A ticker symbol gets reused, so a symbol's history can cover two
// companies. Each segment is one issuer's run, separated from the next by
// a symbol-era boundary.
//
// Start and End are UTC-midnight RFC3339 markers (e.g.
// "2018-06-06T00:00:00Z"), not instants: parsed as a time.Time and
// formatted in US/Eastern it yields the previous evening. Use
// StartDateOnly and EndDateOnly to get the days the segment covers.
type Segment struct {
	Start string `json:"start"`
	End   string `json:"end"`
	Bars  int    `json:"bars"`
}

// StartDateOnly returns the first calendar day the segment covers, in
// YYYY-MM-DD form.
func (s *Segment) StartDateOnly() string {
	return dateOnly(s.Start)
}

// EndDateOnly returns the last calendar day the segment covers, in
// YYYY-MM-DD form.
func (s *Segment) EndDateOnly() string {
	return dateOnly(s.End)
}

// dateOnly trims an RFC3339 timestamp to its calendar day. The proxy
// emits UTC-midnight markers, so the date is the first ten characters.
func dateOnly(value string) string {
	if len(value) >= 10 {
		return value[:10]
	}
	return value
}

// BarsResponse matches the JSON shape returned by the
// market-data-service `/market-data/{ticker}` endpoint.
//
// A symbol's history can cover two companies, and only one issuer's run
// is served: the bars of the other segments are a different security and
// are withheld. Segments lists the issuers' runs the window reaches into,
// ServedSegment is the run the returned bars belong to, and Truncated
// reports that the window reached into more than one run.
type BarsResponse struct {
	Ticker         string `json:"ticker"`
	From           string `json:"from"`
	To             string `json:"to"`
	BackfilledBars int    `json:"backfilled_bars"`
	Bars           []Bar  `json:"bars"`
	// Segments are the issuers' runs of bars the requested window
	// reaches into. A symbol whose history covers two companies has
	// more than one.
	Segments []Segment `json:"segments"`
	// ServedSegment is the segment the bars belong to. The bars of the
	// other segments are not served — they are a different security.
	ServedSegment *Segment `json:"served_segment"`
	// Truncated is true when the requested window reaches into more than
	// one segment, so the bars of the other segments are withheld.
	Truncated bool `json:"truncated"`
	// Interval is the bar size the bars came in ("1d", "1m", "5m",
	// "15m", "30m"). A proxy that predates the field sends no interval;
	// the client then fills in "1d", the effective interval.
	Interval string `json:"interval"`
}

// BatchBarsResponse matches the JSON shape returned by the
// market-data-service `/market-data/batch` endpoint.
//
// Results and Errors together account for every requested symbol: a
// symbol that failed upstream is listed in Errors instead of failing
// the whole request.
type BatchBarsResponse struct {
	Results []BarsResponse `json:"results"`
	Errors  []SymbolError  `json:"errors"`
}

// SymbolError describes a symbol of a batch that could not be served.
type SymbolError struct {
	Ticker     string `json:"ticker"`
	StatusCode int    `json:"status_code"`
	Detail     string `json:"detail"`
}

// Bar is the per-bar OHLCV payload returned by the proxy. We keep this
// type local so callers can convert into their own indicator-friendly
// Bar (e.g. indicators.Bar) at the boundary.
//
// Timestamp is the bar close time in epoch milliseconds. Daily bars
// carry NY midnight; minute / hour bars carry the actual close time.
// There is no separate Date field — derive a calendar day from
// Timestamp if needed.
type Bar struct {
	Ticker     string   `json:"ticker"`
	Timestamp  int64    `json:"timestamp"`
	Open       float64  `json:"open"`
	High       float64  `json:"high"`
	Low        float64  `json:"low"`
	Close      float64  `json:"close"`
	Volume     float64  `json:"volume"`
	VWAP       *float64 `json:"vwap,omitempty"`
	TradeCount *int     `json:"trade_count,omitempty"`
	Source     string   `json:"source"`
}
