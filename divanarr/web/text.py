"""Pure text helpers for the web layer: search folding and number formatting."""

from __future__ import annotations

import unicodedata


NBSP = "\u00a0"  # keeps a value ("6 h 16 m") on one line


def fold(text: str) -> str:
    """Case- and accent-insensitive form of `text` for substring matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.casefold()


def fmt_duration(minutes: int | None) -> str:
    """"1 h 52 m", "2 h" or "52 m"; empty when unknown."""
    if not minutes or minutes <= 0:
        return ""
    hours, rest = divmod(int(minutes), 60)
    if not hours:
        return f"{rest}{NBSP}m"
    return f"{hours}{NBSP}h" if not rest else f"{hours}{NBSP}h{NBSP}{rest}{NBSP}m"


def fmt_rating(rating: float | None) -> str:
    return "" if rating is None else f"{rating:.1f}"
