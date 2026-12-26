"""Ticker symbol normalisation and validation.

Every symbol that can reach a parquet store passes through
:func:`normalise_symbol`: stores build a directory name from the ticker,
so a value containing ``..`` or a path separator would escape the cache
root.
"""
from __future__ import annotations

import re

#: Allowed ticker shape: 1-12 chars from the uppercase alphabet, digits,
#: dot (class shares / region suffix) and hyphen. The leading character
#: must be alphanumeric so ``.`` / ``..`` never name a directory.
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")


def normalise_symbol(raw: str) -> str:
    """Return ``raw`` as an uppercase ticker, or raise :class:`ValueError`.

    ``..`` is rejected explicitly: the character class admits dots, so
    the pattern alone would let a traversal segment through.
    """
    symbol = raw.strip().upper()
    if not _SYMBOL_PATTERN.fullmatch(symbol) or ".." in symbol:
        raise ValueError(f"invalid ticker symbol: {raw!r}")
    return symbol
