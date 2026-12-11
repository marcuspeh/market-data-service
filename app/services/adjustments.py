"""Back-adjustment of raw daily bars for splits and cash dividends.

The parquet cache stores prices exactly as Polygon published them
(``adjusted=false``). The adjusted series is rebuilt on every read from
that immutable raw series plus the ticker's corporate-action records, so
stored numbers never move and reconciliations stay deterministic.

Back-adjustment anchors the series to the issuer's last bar: every bar
strictly *before* an action's date is scaled by that action's factor.

    split     ``split_from / split_to`` for prices, the inverse for volume
    dividend  ``1 - cash_amount / previous_close`` for prices only

A dividend's factor is sized off the previous trading day's close in
split-adjusted basis. ``cash_amount`` is taken from Polygon's
``split_adjusted_cash_amount`` when available, so cash and price are
expressed in the same share basis. Each dividend is sized independently —
no dividend is scaled by another — which keeps the adjusted series
consistent with the true total return.

Two things the caller has to get right for that to hold.

**The anchor is the issuer's last bar, not the request's window.** A bar's
adjusted price must not depend on the window it was asked for, so the
adjustment is anchored to a fixed point of the data.

**Only one issuer's records may touch that issuer's bars.** A ticker
symbol gets reused, and the upstream keeps each issuer's history under
the symbol it traded with, so the corporate-action records for a symbol
can cover two companies. ``era_end`` scopes the records to the issuer the
bars belong to; :func:`_cash_scale` converts the stored cash into that
issuer's basis so a dividend is sized against a price held in the same
share basis.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date
from typing import Any

from app.logging_setup import client

log = client()

SPLIT = "split"
DIVIDEND = "dividend"

PRICE_COLUMNS = ("open", "high", "low", "close")

#: ``distribution_type`` values on Polygon's current ``/stocks/v1/dividends``
#: endpoint. They describe how often a distribution recurs, not what kind
#: of payout it is — every one of them is cash.
_CASH_DISTRIBUTION_TYPES = frozenset({
    "recurring",
    "special",
    "supplemental",
    "irregular",
    "unknown",
    # Legacy alias some payloads still carry in this field.
    "CD",
})

#: ``dividend_type`` values on the deprecated ``/v3/reference/dividends``
#: endpoint. ``CD`` (regular) and ``SC`` (special cash) are cash payouts;
#: ``LT`` / ``ST`` are capital-gain distributions, which don't move the
#: price series.
_CASH_DIVIDEND_TYPES = frozenset({"CD", "SC"})


def split_action(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Normalise a Polygon ``/stocks/v1/splits`` row; ``None`` if unusable."""
    try:
        d = date.fromisoformat(str(payload["execution_date"]))
        split_from = float(payload["split_from"])
        split_to = float(payload["split_to"])
    except (KeyError, TypeError, ValueError):
        log.warn("Skipping malformed split payload: %s", payload)
        return None
    if split_from <= 0 or split_to <= 0:
        log.warn("Skipping split with non-positive ratio: %s", payload)
        return None
    return {
        "date": d,
        "kind": SPLIT,
        "split_from": split_from,
        "split_to": split_to,
        "cash_amount": None,
    }


def dividend_action(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Normalise a Polygon ``/stocks/v1/dividends`` row; ``None`` if unusable."""
    # Polygon has two dividend shapes in the wild:
    #
    # * ``/stocks/v1/dividends`` (current) reports ``distribution_type``
    #   describing the *recurrence* of the distribution — ``recurring``,
    #   ``special``, ``supplemental``, ``irregular``, ``unknown`` — and
    #   only ever carries cash distributions.
    # * ``/v3/reference/dividends`` (deprecated) reported ``dividend_type``
    #   instead, classifying the payout: ``CD`` / ``SC`` are cash,
    #   ``LT`` / ``ST`` are capital gains.
    #
    # Only cash moves the price series; stock dividends already show up as
    # splits and capital-gain distributions are not dividends.
    legacy_type = payload.get("dividend_type")
    if legacy_type is not None and legacy_type not in _CASH_DIVIDEND_TYPES:
        return None

    distribution = payload.get("distribution_type")
    if distribution is not None and distribution not in _CASH_DISTRIBUTION_TYPES:
        return None

    cash = payload.get("split_adjusted_cash_amount")
    if cash is None:
        cash = payload.get("cash_amount")
    try:
        d = date.fromisoformat(str(payload["ex_dividend_date"]))
        amount = float(cash)
    except (KeyError, TypeError, ValueError):
        log.warn("Skipping malformed dividend payload: %s", payload)
        return None
    if amount <= 0:
        return None
    return {
        "date": d,
        "kind": DIVIDEND,
        "split_from": None,
        "split_to": None,
        "cash_amount": amount,
    }


def apply_adjustments(
    rows: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    era_end: date | None = None,
) -> list[dict[str, Any]]:
    """Return ``rows`` split/dividend back-adjusted, sorted by date.

    ``rows`` are cache/Longbridge shaped (``date``, ``open``/``high``/
    ``low``/``close``, ``volume``, optional ``vwap``). Input rows are not
    mutated.

    ``actions`` are the ticker's split and dividend records over the whole
    history the service knows about — which can span two issuers, because
    a ticker symbol gets reused. ``era_end`` is the last date of the
    issuer these rows belong to; only the records inside that issuer's own
    history are applied to them, so a split recorded for the issuer that
    later took the symbol over cannot rebase the earlier issuer's prices.

    A dividend's cash is stored in *today's* share basis (it is Polygon's
    ``split_adjusted_cash_amount``), while the prices are rebased into the
    era's own basis. The cash is therefore brought back into the era's
    basis before it is sized against the prior close: a dividend that
    follows a split would otherwise be sized against a price expressed in
    a different share basis, and the error compounds down the series.
    """
    if not rows or not actions:
        return rows

    rows = sorted(rows, key=lambda r: r["date"])
    bar_dates = [r["date"] for r in rows]

    era_actions = [
        a for a in actions if era_end is None or a["date"] <= era_end
    ]

    split_multipliers = _multipliers(
        (a["date"], a["split_from"] / a["split_to"])
        for a in era_actions
        if a["kind"] == SPLIT
    )
    split_factors = [_factor_at(split_multipliers, d) for d in bar_dates]

    # Dividend drops are measured against the prior close in today's
    # split basis, so size them off the split-adjusted closes.
    split_adjusted_closes = [
        float(row["close"]) * factor for row, factor in zip(rows, split_factors)
    ]
    dividend_multipliers = _multipliers(
        _dividend_drops(
            bar_dates,
            split_adjusted_closes,
            era_actions,
            _cash_scale(actions, era_end),
        )
    )

    out: list[dict[str, Any]] = []
    for row, bar_date, split_factor in zip(rows, bar_dates, split_factors):
        price_factor = split_factor * _factor_at(dividend_multipliers, bar_date)
        volume_factor = 1.0 / split_factor

        adjusted = dict(row)
        for column in PRICE_COLUMNS:
            adjusted[column] = float(row[column]) * price_factor
        if row.get("vwap") is not None:
            adjusted["vwap"] = float(row["vwap"]) * price_factor
        adjusted["volume"] = float(row["volume"]) * volume_factor
        out.append(adjusted)
    return out


def _dividend_drops(
    bar_dates: list[date],
    split_adjusted_closes: list[float],
    actions: list[dict[str, Any]],
    cash_scale: float = 1.0,
) -> list[tuple[date, float]]:
    """``(ex_date, price_multiplier)`` for each usable cash dividend.

    Each dividend is sized off the prior close in *split-adjusted* basis
    only. The earlier implementation multiplied that close by the product
    of every dividend that post-dates this one, which double-counted those
    later dividends and left the adjusted series slightly inconsistent with
    the true total return.

    ``cash_scale`` brings the stored cash into the basis the closes are
    expressed in — see :func:`_cash_scale`.
    """
    dividends = sorted(
        (a for a in actions if a["kind"] == DIVIDEND), key=lambda a: a["date"]
    )

    drops: list[tuple[date, float]] = []
    for dividend in dividends:
        index = bisect_left(bar_dates, dividend["date"]) - 1
        if index < 0:
            # No prior bar to size the drop against (ex-date precedes the
            # cached history); the bar series is already in the right basis.
            continue
        previous_close = split_adjusted_closes[index]
        if previous_close <= 0:
            continue
        cash = float(dividend["cash_amount"]) * cash_scale
        multiplier = 1.0 - cash / previous_close
        if multiplier <= 0:
            log.warn(
                "Ignoring dividend of %s on %s: it exceeds the previous close",
                dividend["cash_amount"], dividend["date"],
            )
            continue
        drops.append((dividend["date"], multiplier))
    return drops


def _cash_scale(
    actions: list[dict[str, Any]],
    era_end: date | None,
) -> float:
    """The factor that brings a stored cash amount into the era's basis.

    The stored cash is Polygon's ``split_adjusted_cash_amount``: the cash
    expressed in today's share basis, i.e. after every split recorded
    since the ex-date. The prices are rebased into the era's own basis
    instead, which differs from today's by the splits recorded *after* the
    era ended — records that belong to the issuer which later took the
    symbol over, and that mean nothing to this era's prices.

    Without the conversion, a dividend is sized against a price held in a
    different share basis: the drop it removes is wrong by the split ratio,
    and the error compounds over every dividend before it.
    """
    if era_end is None:
        return 1.0

    cross = 1.0
    for action in actions:
        if action["kind"] == SPLIT and action["date"] > era_end:
            cross *= action["split_from"] / action["split_to"]
    return 1.0 / cross


def _multipliers(
    events: Any,
) -> tuple[list[date], list[float]]:
    """Suffix products for ``(date, multiplier)`` events.

    Returns ``(dates_ascending, suffix)`` where ``suffix[i]`` is the
    product of every multiplier at index ``i`` or later.
    """
    ordered = sorted(events, key=lambda e: e[0])
    if not ordered:
        return [], []

    dates = [e[0] for e in ordered]
    suffix = [1.0] * (len(ordered) + 1)
    for i in range(len(ordered) - 1, -1, -1):
        suffix[i] = suffix[i + 1] * ordered[i][1]
    return dates, suffix


def _factor_at(multipliers: tuple[list[date], list[float]], bar_date: date) -> float:
    """Product of every action strictly *after* ``bar_date``."""
    dates, suffix = multipliers
    if not dates:
        return 1.0
    return suffix[bisect_right(dates, bar_date)]
