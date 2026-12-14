package marketdata

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"time"
)

// Client is a thin HTTP client for the market-data-service proxy.
// It mirrors the routers exposed by ../market-data-service/app/main.py:
//   - GET /constituents?etf=SPY&date=YYYY-MM-DD
//   - GET /constituents?etf=SPY&from=YYYY-MM-DD&to=YYYY-MM-DD
//   - GET /market-data/{ticker}?from=YYYY-MM-DD&to=YYYY-MM-DD
//   - POST /market-data/batch
//   - GET /market-calendar?date=YYYY-MM-DD
type Client struct {
	baseURL string
}

// NewClient returns a Client targeting the market-data-service proxy.
// An empty baseURL defaults to the local default (http://localhost:8001).
func NewClient(baseURL string) *Client {
	if baseURL == "" {
		baseURL = "http://localhost:8001"
	}
	return &Client{baseURL: baseURL}
}

func (c *Client) do(ctx context.Context, req *http.Request, out interface{}) error {
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return fmt.Errorf("failed to fetch from remote: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		var errResp struct {
			Detail string `json:"detail"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&errResp); err == nil && errResp.Detail != "" {
			return fmt.Errorf("remote server returned error: %s", errResp.Detail)
		}
		return fmt.Errorf("remote server returned status: %d", resp.StatusCode)
	}

	if out != nil {
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
			return fmt.Errorf("failed to decode response: %w", err)
		}
	}
	return nil
}

// GetConstituents returns the constituents snapshot for the given ETF
// symbol on the given date. `date` is interpreted as a calendar day; the
// proxy expects YYYY-MM-DD.
func (c *Client) GetConstituents(ctx context.Context, symbol string, date time.Time) (*ConstituentResponse, error) {
	q := url.Values{}
	q.Set("etf", symbol)
	q.Set("date", date.Format("2006-01-02"))

	endpoint := fmt.Sprintf("%s/constituents?%s", c.baseURL, q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to create request: %w", err)
	}

	var result ConstituentResponse
	if err := c.do(ctx, req, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

// GetConstituentsRange returns the constituents snapshots for the given
// ETF symbol across `from` (inclusive) to `to` (inclusive, defaults to
// today on the proxy side when zero). Dates with no snapshot are omitted.
func (c *Client) GetConstituentsRange(ctx context.Context, symbol string, from, to time.Time) (*ConstituentRangeResponse, error) {
	q := url.Values{}
	q.Set("etf", symbol)
	q.Set("from", from.Format("2006-01-02"))
	if !to.IsZero() {
		q.Set("to", to.Format("2006-01-02"))
	}

	endpoint := fmt.Sprintf("%s/constituents?%s", c.baseURL, q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to create request: %w", err)
	}

	var result ConstituentRangeResponse
	if err := c.do(ctx, req, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

// GetBars returns daily OHLCV bars for `ticker` between `from` (inclusive)
// and `to` (inclusive, defaults to today on the proxy side).
//
// The signature is fixed by external consumers that declare a
// MarketSource interface, so the interval lives in
// GetBarsWithInterval instead.
func (c *Client) GetBars(ctx context.Context, ticker string, from, to time.Time) (*BarsResponse, error) {
	return c.getBars(ctx, ticker, from, to, "")
}

// GetBarsWithInterval returns OHLCV bars for `ticker` at the given
// interval ("1d", "1m", "5m", "15m", "30m") between `from` (inclusive)
// and `to` (inclusive, defaults to today on the proxy side).
func (c *Client) GetBarsWithInterval(ctx context.Context, ticker string, from, to time.Time, interval string) (*BarsResponse, error) {
	return c.getBars(ctx, ticker, from, to, interval)
}

func (c *Client) getBars(ctx context.Context, ticker string, from, to time.Time, interval string) (*BarsResponse, error) {
	q := url.Values{}
	q.Set("from", from.Format("2006-01-02"))
	if !to.IsZero() {
		q.Set("to", to.Format("2006-01-02"))
	}
	// An empty interval leaves the parameter off the wire, so a daily
	// request is byte-identical to one made before intervals existed.
	if interval != "" {
		q.Set("interval", interval)
	}

	endpoint := fmt.Sprintf("%s/market-data/%s?%s", c.baseURL, url.PathEscape(ticker), q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to create request: %w", err)
	}

	var result BarsResponse
	if err := c.do(ctx, req, &result); err != nil {
		return nil, err
	}
	// A proxy that predates the interval field leaves it empty; the
	// effective interval is still daily.
	if result.Interval == "" {
		result.Interval = "1d"
	}
	return &result, nil
}

// GetBarsBatch returns daily OHLCV bars for several symbols at once,
// over the same window. The proxy fetches the symbols independently: one
// symbol failing upstream comes back in Errors instead of failing the
// whole call.
//
// The signature is fixed by external consumers that declare a
// MarketSource interface, so the interval lives in
// GetBarsBatchWithInterval instead.
func (c *Client) GetBarsBatch(ctx context.Context, symbols []string, from, to time.Time) (*BatchBarsResponse, error) {
	return c.getBarsBatch(ctx, symbols, from, to, "")
}

// GetBarsBatchWithInterval returns OHLCV bars for several symbols at
// once, over the same window, at the given interval ("1d", "1m", "5m",
// "15m", "30m").
func (c *Client) GetBarsBatchWithInterval(ctx context.Context, symbols []string, from, to time.Time, interval string) (*BatchBarsResponse, error) {
	return c.getBarsBatch(ctx, symbols, from, to, interval)
}

func (c *Client) getBarsBatch(ctx context.Context, symbols []string, from, to time.Time, interval string) (*BatchBarsResponse, error) {
	body := map[string]interface{}{
		"symbols": symbols,
		"from":    from.Format("2006-01-02"),
	}
	if !to.IsZero() {
		body["to"] = to.Format("2006-01-02")
	}
	// An empty interval leaves the field out of the body, so a daily
	// request is byte-identical to one made before intervals existed.
	if interval != "" {
		body["interval"] = interval
	}

	payload, err := json.Marshal(body)
	if err != nil {
		return nil, fmt.Errorf("failed to encode request: %w", err)
	}

	endpoint := fmt.Sprintf("%s/market-data/batch", c.baseURL)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		return nil, fmt.Errorf("failed to create request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")

	var result BatchBarsResponse
	if err := c.do(ctx, req, &result); err != nil {
		return nil, err
	}
	// A proxy that predates the interval field leaves it empty; the
	// effective interval is still daily.
	for i := range result.Results {
		if result.Results[i].Interval == "" {
			result.Results[i].Interval = "1d"
		}
	}
	return &result, nil
}

// GetMarketCalendar returns the market session status for a single
// calendar date. `date` is interpreted as a US/Eastern calendar day; the
// proxy expects YYYY-MM-DD.
//
// The response reports whether the exchange traded, whether the date was
// a market holiday, whether the session was shortened, and the session
// open/close times. A date outside the supported calendar range comes
// back as HTTP 400.
func (c *Client) GetMarketCalendar(ctx context.Context, date time.Time) (*MarketCalendarResponse, error) {
	q := url.Values{}
	q.Set("date", date.Format("2006-01-02"))

	endpoint := fmt.Sprintf("%s/market-calendar?%s", c.baseURL, q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to create request: %w", err)
	}

	var result MarketCalendarResponse
	if err := c.do(ctx, req, &result); err != nil {
		return nil, err
	}
	return &result, nil
}
