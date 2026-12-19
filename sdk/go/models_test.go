package marketdata

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

// multiEraBody is the shape the proxy returns for a symbol whose history
// covers two issuers: the window reaches into both runs, only one is
// served, and the response says so.
const multiEraBody = `{
  "ticker": "MON",
  "from": "2018-06-06T00:00:00Z",
  "to": "2021-03-16T00:00:00Z",
  "backfilled_bars": 0,
  "bars": [
    {
      "ticker": "MON",
      "timestamp": 1615857600000,
      "open": 9.78,
      "high": 9.81,
      "low": 9.76,
      "close": 9.7852,
      "volume": 1822.0,
      "vwap": 9.78,
      "trade_count": 62,
      "source": "cache"
    }
  ],
  "segments": [
    {"start": "2018-06-06T00:00:00Z", "end": "2020-12-31T00:00:00Z", "bars": 470},
    {"start": "2021-03-16T00:00:00Z", "end": "2021-03-16T00:00:00Z", "bars": 1}
  ],
  "served_segment": {
    "start": "2021-03-16T00:00:00Z",
    "end": "2021-03-16T00:00:00Z",
    "bars": 1
  },
  "truncated": true
}`

// singleEraBody is the shape for a symbol whose history is one issuer's.
const singleEraBody = `{
  "ticker": "AAPL",
  "from": "2026-03-02T00:00:00Z",
  "to": "2026-03-02T00:00:00Z",
  "backfilled_bars": 0,
  "bars": [],
  "segments": [
    {"start": "2026-03-02T00:00:00Z", "end": "2026-03-02T00:00:00Z", "bars": 1}
  ],
  "served_segment": {
    "start": "2026-03-02T00:00:00Z",
    "end": "2026-03-02T00:00:00Z",
    "bars": 1
  },
  "truncated": false
}`

// serveBody returns a handler that answers every request with body.
func serveBody(body string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	})
}

const constituentsRangeBody = `{
  "symbol": "SPY",
  "from": "2026-08-10",
  "to": "2026-08-12",
  "source": "parquet",
  "snapshots": [
    {"date": "2026-08-10", "constituents": ["NVDA", "AAPL"]},
    {"date": "2026-08-12", "constituents": ["NVDA", "MSFT"]}
  ]
}`

func TestGetConstituentsRangeDecodesSnapshotsAndSendsRangeParams(t *testing.T) {
	var gotQuery url.Values
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotQuery = r.URL.Query()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(constituentsRangeBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetConstituentsRange(
		context.Background(),
		"SPY",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 8, 12, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetConstituentsRange failed: %v", err)
	}

	if got, want := gotQuery.Get("etf"), "SPY"; got != want {
		t.Errorf("etf = %q, want %q", got, want)
	}
	if got, want := gotQuery.Get("from"), "2026-08-10"; got != want {
		t.Errorf("from = %q, want %q", got, want)
	}
	if got, want := gotQuery.Get("to"), "2026-08-12"; got != want {
		t.Errorf("to = %q, want %q", got, want)
	}
	if resp.Symbol != "SPY" || resp.From != "2026-08-10" || resp.To != "2026-08-12" {
		t.Errorf("response metadata = %+v", resp)
	}
	if len(resp.Snapshots) != 2 {
		t.Fatalf("len(Snapshots) = %d, want 2", len(resp.Snapshots))
	}
	if got, want := resp.Snapshots[0].Date, "2026-08-10"; got != want {
		t.Errorf("Snapshots[0].Date = %q, want %q", got, want)
	}
	if got, want := resp.Snapshots[1].Constituents, []string{"NVDA", "MSFT"}; len(got) != len(want) || got[0] != want[0] || got[1] != want[1] {
		t.Errorf("Snapshots[1].Constituents = %v, want %v", got, want)
	}
}

func TestGetBarsDecodesGzippedResponse(t *testing.T) {
	var gotAcceptEncoding string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAcceptEncoding = r.Header.Get("Accept-Encoding")

		var buf bytes.Buffer
		zw := gzip.NewWriter(&buf)
		if _, err := zw.Write([]byte(singleEraBody)); err != nil {
			t.Fatalf("gzip write: %v", err)
		}
		if err := zw.Close(); err != nil {
			t.Fatalf("gzip close: %v", err)
		}

		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Content-Encoding", "gzip")
		_, _ = w.Write(buf.Bytes())
	}))
	defer srv.Close()

	client := NewClient(srv.URL)
	got, err := client.GetBars(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBars: %v", err)
	}
	if !strings.Contains(gotAcceptEncoding, "gzip") {
		t.Fatalf("expected client to advertise gzip, got %q", gotAcceptEncoding)
	}
	if got.Ticker != "AAPL" {
		t.Fatalf("ticker = %q, want AAPL", got.Ticker)
	}
}

func TestGetConstituentsRangeOmitsZeroTo(t *testing.T) {
	var gotQuery url.Values
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotQuery = r.URL.Query()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(constituentsRangeBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetConstituentsRange(
		context.Background(),
		"SPY",
		time.Date(2026, 8, 10, 0, 0, 0, 0, time.UTC),
		time.Time{},
	); err != nil {
		t.Fatalf("GetConstituentsRange failed: %v", err)
	}

	if got := gotQuery.Get("to"); got != "" {
		t.Errorf("to = %q, want omitted", got)
	}
}

func TestBarsResponseDecodesTheSymbolEraFields(t *testing.T) {
	var resp BarsResponse
	if err := json.Unmarshal([]byte(multiEraBody), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}

	if !resp.Truncated {
		t.Error("Truncated = false, want true: the window reaches into two issuers")
	}
	if len(resp.Segments) != 2 {
		t.Fatalf("len(Segments) = %d, want 2", len(resp.Segments))
	}
	if got, want := resp.Segments[0].Bars, 470; got != want {
		t.Errorf("Segments[0].Bars = %d, want %d", got, want)
	}
	if got, want := resp.Segments[1].Start, "2021-03-16T00:00:00Z"; got != want {
		t.Errorf("Segments[1].Start = %q, want %q", got, want)
	}
	if resp.ServedSegment == nil {
		t.Fatal("ServedSegment = nil, want the segment the bars belong to")
	}
	if got, want := resp.ServedSegment.Bars, 1; got != want {
		t.Errorf("ServedSegment.Bars = %d, want %d", got, want)
	}
	if got, want := resp.ServedSegment.Start, "2021-03-16T00:00:00Z"; got != want {
		t.Errorf("ServedSegment.Start = %q, want %q", got, want)
	}
}

func TestBarsResponseDecodesASingleIssuer(t *testing.T) {
	var resp BarsResponse
	if err := json.Unmarshal([]byte(singleEraBody), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}

	if resp.Truncated {
		t.Error("Truncated = true, want false: one issuer covers the window")
	}
	if len(resp.Segments) != 1 {
		t.Fatalf("len(Segments) = %d, want 1", len(resp.Segments))
	}
	if resp.ServedSegment == nil {
		t.Fatal("ServedSegment = nil, want the segment the bars belong to")
	}
}

func TestSegmentDateOnly(t *testing.T) {
	s := Segment{Start: "2018-06-06T00:00:00Z", End: "2020-12-31T00:00:00Z"}

	if got, want := s.StartDateOnly(), "2018-06-06"; got != want {
		t.Errorf("StartDateOnly() = %q, want %q", got, want)
	}
	if got, want := s.EndDateOnly(), "2020-12-31"; got != want {
		t.Errorf("EndDateOnly() = %q, want %q", got, want)
	}
}

// A response that predates the symbol-era fields must still decode: the
// zero value is one issuer and nothing withheld.
func TestBarsResponseDecodesWithoutTheSymbolEraFields(t *testing.T) {
	const body = `{
      "ticker": "AAPL",
      "from": "2026-03-02T00:00:00Z",
      "to": "2026-03-02T00:00:00Z",
      "backfilled_bars": 0,
      "bars": []
    }`

	var resp BarsResponse
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if resp.Truncated {
		t.Error("Truncated = true, want false")
	}
	if resp.ServedSegment != nil {
		t.Errorf("ServedSegment = %+v, want nil", resp.ServedSegment)
	}
	if len(resp.Segments) != 0 {
		t.Errorf("len(Segments) = %d, want 0", len(resp.Segments))
	}
}

// The client must carry the era fields through to the caller: a Go
// consumer cannot detect a withheld segment it cannot see.
func TestGetBarsCarriesTheSymbolEraFields(t *testing.T) {
	server := httptest.NewServer(serveBody(multiEraBody))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetBars(
		context.Background(),
		"MON",
		time.Date(2018, 6, 6, 0, 0, 0, 0, time.UTC),
		time.Date(2021, 3, 16, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBars failed: %v", err)
	}

	if !resp.Truncated {
		t.Error("Truncated = false, want true")
	}
	if len(resp.Segments) != 2 {
		t.Fatalf("len(Segments) = %d, want 2", len(resp.Segments))
	}
	if resp.ServedSegment == nil {
		t.Fatal("ServedSegment = nil, want the segment the bars belong to")
	}
}

func TestGetBarsBatchCarriesTheSymbolEraFields(t *testing.T) {
	const body = `{"results": [` + multiEraBody + `], "errors": []}`

	server := httptest.NewServer(serveBody(body))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetBarsBatch(
		context.Background(),
		[]string{"MON"},
		time.Date(2018, 6, 6, 0, 0, 0, 0, time.UTC),
		time.Date(2021, 3, 16, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBarsBatch failed: %v", err)
	}
	if len(resp.Results) != 1 {
		t.Fatalf("len(Results) = %d, want 1", len(resp.Results))
	}
	if !resp.Results[0].Truncated {
		t.Error("Truncated = false, want true")
	}
	if len(resp.Results[0].Segments) != 2 {
		t.Errorf("len(Segments) = %d, want 2", len(resp.Results[0].Segments))
	}
	if resp.Results[0].ServedSegment == nil {
		t.Error("ServedSegment = nil, want the segment the bars belong to")
	}
}

// The proxy reports the bar size it served, so a caller can tell a daily
// answer from an intraday one.
func TestBarsResponseDecodesTheInterval(t *testing.T) {
	const body = `{
      "ticker": "AAPL",
      "from": "2026-03-02T00:00:00Z",
      "to": "2026-03-02T00:00:00Z",
      "interval": "5m",
      "backfilled_bars": 0,
      "bars": []
    }`

	var resp BarsResponse
	if err := json.Unmarshal([]byte(body), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if got, want := resp.Interval, "5m"; got != want {
		t.Errorf("Interval = %q, want %q", got, want)
	}
}

// A proxy that predates the interval field must still decode. The struct
// itself stays empty; the client fills in the default.
func TestBarsResponseDecodesWithoutTheInterval(t *testing.T) {
	var resp BarsResponse
	if err := json.Unmarshal([]byte(singleEraBody), &resp); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if resp.Interval != "" {
		t.Errorf("Interval = %q, want empty", resp.Interval)
	}
}

// GetBars must stay wire-identical to what it was before intervals
// existed: external consumers pin this signature.
func TestGetBarsSendsNoInterval(t *testing.T) {
	var query string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query = r.URL.RawQuery
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(singleEraBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBars(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	); err != nil {
		t.Fatalf("GetBars failed: %v", err)
	}

	if strings.Contains(query, "interval") {
		t.Errorf("query = %q, want no interval parameter", query)
	}
}

func TestGetBarsWithIntervalSendsTheInterval(t *testing.T) {
	var query string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query = r.URL.RawQuery
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(singleEraBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsWithInterval(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		"5m",
	); err != nil {
		t.Fatalf("GetBarsWithInterval failed: %v", err)
	}

	if got, want := query, "from=2026-03-02&interval=5m&to=2026-03-02"; got != want {
		t.Errorf("query = %q, want %q", got, want)
	}
}

func TestGetBarsBatchSendsNoInterval(t *testing.T) {
	var body []byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results": [], "errors": []}`))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsBatch(
		context.Background(),
		[]string{"AAPL"},
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Time{},
	); err != nil {
		t.Fatalf("GetBarsBatch failed: %v", err)
	}

	var decoded map[string]interface{}
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if _, ok := decoded["interval"]; ok {
		t.Errorf("body = %s, want no interval field", body)
	}
}

func TestGetBarsBatchWithIntervalSendsTheInterval(t *testing.T) {
	var body []byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results": [], "errors": []}`))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsBatchWithInterval(
		context.Background(),
		[]string{"AAPL"},
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Time{},
		"1m",
	); err != nil {
		t.Fatalf("GetBarsBatchWithInterval failed: %v", err)
	}

	var decoded map[string]interface{}
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if got, want := decoded["interval"], "1m"; got != want {
		t.Errorf("interval = %v, want %q", got, want)
	}
}

// A proxy that predates the interval field sends no interval; the
// effective interval is still daily, so the client fills it in.
func TestGetBarsDefaultsTheIntervalToDaily(t *testing.T) {
	server := httptest.NewServer(serveBody(singleEraBody))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetBars(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBars failed: %v", err)
	}

	if got, want := resp.Interval, "1d"; got != want {
		t.Errorf("Interval = %q, want %q", got, want)
	}
}

// A proxy that does report the interval keeps it.
func TestGetBarsKeepsTheReportedInterval(t *testing.T) {
	const body = `{
      "ticker": "AAPL",
      "from": "2026-03-02T00:00:00Z",
      "to": "2026-03-02T00:00:00Z",
      "interval": "5m",
      "backfilled_bars": 0,
      "bars": []
    }`

	server := httptest.NewServer(serveBody(body))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetBars(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBars failed: %v", err)
	}

	if got, want := resp.Interval, "5m"; got != want {
		t.Errorf("Interval = %q, want %q", got, want)
	}
}

// The batch results carry the same default.
func TestGetBarsBatchDefaultsTheIntervalToDaily(t *testing.T) {
	const body = `{"results": [` + singleEraBody + `], "errors": []}`

	server := httptest.NewServer(serveBody(body))
	defer server.Close()

	client := NewClient(server.URL)
	resp, err := client.GetBarsBatch(
		context.Background(),
		[]string{"AAPL"},
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	)
	if err != nil {
		t.Fatalf("GetBarsBatch failed: %v", err)
	}

	if len(resp.Results) != 1 {
		t.Fatalf("len(Results) = %d, want 1", len(resp.Results))
	}
	if got, want := resp.Results[0].Interval, "1d"; got != want {
		t.Errorf("Interval = %q, want %q", got, want)
	}
}

func TestGetBarsWithOptionsSendsUnadjusted(t *testing.T) {
	var query string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query = r.URL.RawQuery
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(singleEraBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsWithOptions(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		BarsOptions{Interval: "5m", Unadjusted: true},
	); err != nil {
		t.Fatalf("GetBarsWithOptions failed: %v", err)
	}

	if got, want := query, "adjusted=false&from=2026-03-02&interval=5m&to=2026-03-02"; got != want {
		t.Errorf("query = %q, want %q", got, want)
	}
}

func TestGetBarsOmitsTheDefaultAdjusted(t *testing.T) {
	var query string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query = r.URL.RawQuery
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(singleEraBody))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBars(
		context.Background(),
		"AAPL",
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
	); err != nil {
		t.Fatalf("GetBars failed: %v", err)
	}

	if strings.Contains(query, "adjusted") {
		t.Errorf("query = %q, want no adjusted parameter", query)
	}
}

func TestGetBarsBatchWithOptionsSendsUnadjusted(t *testing.T) {
	var body []byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results": [], "errors": []}`))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsBatchWithOptions(
		context.Background(),
		[]string{"AAPL"},
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Time{},
		BarsOptions{Interval: "1m", Unadjusted: true},
	); err != nil {
		t.Fatalf("GetBarsBatchWithOptions failed: %v", err)
	}

	var decoded map[string]interface{}
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if got, want := decoded["adjusted"], false; got != want {
		t.Errorf("adjusted = %v, want %v", got, want)
	}
	if got, want := decoded["interval"], "1m"; got != want {
		t.Errorf("interval = %v, want %q", got, want)
	}
}

func TestGetBarsBatchOmitsTheDefaultAdjusted(t *testing.T) {
	var body []byte
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results": [], "errors": []}`))
	}))
	defer server.Close()

	client := NewClient(server.URL)
	if _, err := client.GetBarsBatch(
		context.Background(),
		[]string{"AAPL"},
		time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC),
		time.Time{},
	); err != nil {
		t.Fatalf("GetBarsBatch failed: %v", err)
	}

	var decoded map[string]interface{}
	if err := json.Unmarshal(body, &decoded); err != nil {
		t.Fatalf("decode failed: %v", err)
	}
	if _, ok := decoded["adjusted"]; ok {
		t.Errorf("body = %s, want no adjusted field", body)
	}
}
