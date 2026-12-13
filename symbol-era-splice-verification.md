# Verification Report: `fix/symbol-era-splice`

**Branch:** `fix/symbol-era-splice` (unstaged changes on top of `0025ca5` / `main`)  
**Date:** 2026-12-12  

## Changed Files Reviewed

- `README.md`
- `app/api/schemas.py`
- `app/services/adjustments.py`
- `app/services/market_bars_store.py`
- `app/services/market_data_service.py`
- `sdk/python/src/market_data_service_sdk/__init__.py`
- `sdk/python/src/market_data_service_sdk/client.py`
- `sdk/python/src/market_data_service_sdk/models.py`
- `tests/app/services/test_market_data_service.py`
- Untracked: `market-data-service-basis-break.md`

---

## Verification Checks Run

| Check | Command | Outcome | Notes |
|---|---|---|---|
| Main test suite | `uv run pytest -v` | **351 passed** (16.15s) | Includes new `TestSymbolEras`, `TestAdjustmentBasis`, `TestReconcileTicker` and `TestSegmentAnnotations` cases using mocked upstreams (`AsyncMock`) |
| Python SDK tests | `sdk/python/.venv/bin/pytest sdk/python/tests -v` | **16 passed** (0.07s) | Existing client tests pass; no tests exercise `segments`, `served_segment`, or `truncated` |
| Schema & Python SDK round-trip | Inline Python checks via `.venv/bin/python` and `sdk/python/.venv/bin/python` | **Passed** | Verified `build_bars_response` serialization and `_build_bars_response` deserialization of `Segment` / `truncated` |
| `write_bars` idempotency | Inline Python check via `.venv/bin/python` | **Passed** | Verified `write_bars` returns `1` on first write and `0` on rewrite of the same date |
| Go SDK | `cd sdk/go && go test ./...` | **ok** | New `models_test.go` covers the symbol-era fields end to end through the client |
| Linter | `uv run ruff check .` | 119 pre-existing errors | None introduced by this branch; the 4 in the touched files are pre-existing (`G010` ×2, `UP017`, `RUF007`) |

---

## Issues Found

### 1. ~~`era_end = served.end` breaks live-day splits and dividends on the current issuer~~ — **FIXED**

> **Fix:** `app/services/market_data_service.py` now sets
> `era_end = today if served is segments[-1] else served.end`. The last
> segment is the symbol's current issuer, so its era runs up to today even
> though the cache only holds bars up to the last completed session: an
> action dated today is inside `era_actions` and `_cash_scale` no longer
> treats today's split as a later issuer's. An era that has been taken
> over is still bounded by its own last bar.
>
> **Tests:** `test_a_split_dated_today_rebases_the_era_before_it` and
> `test_a_dividend_is_sized_in_the_share_basis_of_today` in
> `tests/app/services/test_market_data_service.py` — both fail against
> the unfixed code and pass with it.

- **Files:** `app/services/market_data_service.py` (lines 286–303), `app/services/adjustments.py` (lines 164–187, 247–271)
- **Details:** `served.end` is computed from `window.dates` read with `before=today`, so `served.end` is at most yesterday. When `start <= today <= end` and today has a live Longbridge bar *and* a split or dividend dated `today`:
  1. `era_actions` filters `a["date"] <= era_end`, excluding today's action from adjusting historical bars relative to today's live post-split/ex-dividend bar.
  2. `_cash_scale` treats today's split (`action["date"] > era_end`) as belonging to a later issuer and divides prior dividend cash amounts by today's split ratio.
- **Fix direction:** When `served is segments[-1]` (the active issuer), set `era_end = today` (or `None`) instead of `served.end`.

### 2. ~~Live bar is skipped when the window starts after the last cached session~~ — **FIXED**

> **Fix:** `app/services/market_data_service.py` now sets
> `live_is_current = served is None or served is segments[-1]`. When no
> segment resolves for the request, no cached bar was added to `rows`
> either, so the live bar stands alone and is not a splice.
>
> **Tests:** `test_live_bar_is_served_when_the_window_starts_after_the_cache`
> in `tests/app/services/test_market_data_service.py` — fails against the
> unfixed code and passes with it.

- **File:** `app/services/market_data_service.py` (lines 248–254)
- **Details:** `live_is_current = not segments or (served is not None and served is segments[-1])` evaluates to `False` when `segments` is non-empty and `served` is `None`.
- **Example:** If the cache ends on Friday and a Monday request queries `from=Saturday` (or Sunday) `to=Monday`, `start <= historical_end` is `True`, Polygon returns no weekend bars, `_resolve_segment` returns `None`, and `live_is_current` becomes `False` — omitting Monday's Longbridge bar even though zero earlier-issuer bars were added to `rows`.
- **Fix direction:** `live_is_current = served is None or served is segments[-1]`.

### 3. ~~Transient `PolygonError` in `_confirm_holes` caches unchecked gaps as empty~~ — **FIXED**

> **Fix:** `_confirm_holes` now returns `(bars_written, confirmed)`. It
> returns `confirmed=False` only when the upstream could not be asked, and
> `get_bars` then leaves `self._empty_holes[ticker]` untouched instead of
> recording the unchecked gap as confirmed-empty.
>
> **Tests:** `test_a_failed_upstream_check_is_asked_again_on_the_next_request`
> in `tests/app/services/test_market_data_service.py` — fails against the
> unfixed code and passes with it.

- **File:** `app/services/market_data_service.py` (lines 168–197, 664–674)
- **Details:** When `_confirm_holes` catches `PolygonError` and returns `0`, `get_bars` still unconditionally writes all `gaps` into `self._empty_holes[ticker]`. Any missing-data gap whose upstream check failed (e.g., HTTP 429/502) is then skipped for `BOUNDARY_TTL_SECONDS` (300s).

### 4. ~~`_sync_actions` window still depends on request `end`~~ — **FIXED**

> **Fix:** the action sync now covers the era's own history up to
> `today` — the same window the read path consumes — rather than the
> request's window. `_confirm_holes`'s segment resolution moved above the
> sync so the era is known before the window is computed.
>
> **Tests:** `test_action_sync_window_is_the_era_not_the_request`,
> `test_a_narrow_request_syncs_the_actions_a_wide_one_would` and
> `test_a_bar_is_priced_the_same_after_a_narrow_and_a_wide_request` in
> `tests/app/services/test_market_data_service.py` — all fail against
> the unfixed code and pass with it.

- **File:** `app/services/market_data_service.py` (lines 212–217, 564–577)
- **Details:** `_sync_actions(ticker, cache_start, min(end, today))` bounds the corporate-action sync by the request's `end` rather than `today` (or `served.start - LOOKBACK .. today`). On a warm bar cache where newer actions have not yet been synced, a narrow-`to` request and a wide-`to` request miss the `_action_synced_window` cache check and can observe different action sets on disk.

### 5. ~~Weekly `reconcile_ticker` still refetches multi-era tickers in full~~ — **FIXED**

> **Fix:** `_has_interior_gap` is replaced by `_missing_data_holes`, which
> reuses the read path's era rule: a hole spanning at least
> `ERA_GAP_MIN_SESSIONS` sessions is the seam between two issuers, not
> missing data. `reconcile_ticker` now refetches only the holes that are
> missing data, and only each hole's own span — not the whole covered
> window.
>
> **Tests:** `test_a_symbol_era_boundary_is_not_refetched` and
> `test_a_missing_session_is_repaired_with_a_narrow_fetch` in
> `tests/app/services/test_reconciliation.py` — both fail against the
> unfixed code and pass with it.

- **File:** `app/services/market_data_service.py` (lines 447–468)
- **Details:** `reconcile_ticker` was not updated for symbol eras and still calls `_has_interior_gap(cached_dates, first, historical_end)`, refetching `first..historical_end` whenever an era boundary exists.

### 6. ~~Minor type-hint and count edge cases~~ — **FIXED**

> **Fix:** `_segments` now annotates `gaps` as the 4-tuples `_gaps`
> returns, and a drift guard asserts the two agree. `write_bars`
> deduplicates by date before writing, so a date that arrives twice is
> one date of history: counted once and stored once, whichever branch
> runs.
>
> **Tests:** `test_the_new_count_matches_the_merged_count` and
> `test_a_duplicate_date_keeps_one_row` in
> `tests/app/services/test_market_bars_store.py`, plus
> `test_segments_annotates_the_gaps_the_gaps_helper_returns` in
> `tests/app/services/test_market_data_service.py` — all fail against
> the unfixed code and pass with it.

- **File:** `app/services/market_data_service.py` (line 686): `_segments` annotates `gaps` as `list[tuple[int, date, date]]`, whereas `_gaps` returns 4-tuples `list[tuple[int, date, date, int]]`.
- **File:** `app/services/market_bars_store.py` (lines 370–378): `_write_year` counts unique dates on the `path.exists()` branch (`len({...} - known)`) but `len(new_df)` on a new file.

---

## Coverage & SDK Gaps

- ~~**Go SDK not updated**~~ — **FIXED:** `sdk/go/models.go` `BarsResponse` now carries `Segments`, `ServedSegment` and `Truncated`, with a `Segment` type carrying `Start`, `End` and `Bars`. `sdk/go/models_test.go` is new: the SDK had no tests at all, which is why the gap went unnoticed. The tests decode both a multi-era and a single-era payload, and a payload that predates the fields.
- **Missing API & SDK tests for new fields:** `segments`, `served_segment`, and `truncated` are not covered in `tests/app/api/test_market_data_batch_api.py` or `sdk/python/tests/test_client.py`, and `tests/app/services/test_adjustments.py` does not directly unit-test `era_end` or `_cash_scale`.
- **T4 from `market-data-service-basis-break.md`:** Plausibility checks (`volume`/`trade_count`) on far-side bars were not implemented; instead, symbol eras are isolated via `segments` / `served_segment` / `truncated`. The untracked `market-data-service-basis-break.md` file remains in the working tree.
