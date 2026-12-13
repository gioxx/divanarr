"""Tiny JSON-backed translations: `it` falls back to `en`, `en` falls back to the key."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

LANGS = ("it", "en")
DEFAULT_LANG = "en"
_LOCALES = Path(__file__).parent / "locales"

_MONTHS = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "it": ("gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"),
}

_CATALOGS: dict[str, dict[str, str]] = {
    lang: json.loads((_LOCALES / f"{lang}.json").read_text(encoding="utf-8")) for lang in LANGS
}


def t(lang: str, key: str, **fmt) -> str:
    text = _CATALOGS.get(lang, {}).get(key)
    if text is None:
        text = _CATALOGS[DEFAULT_LANG].get(key, key)
    return text.format(**fmt) if fmt else text


def relative_time(lang: str, when: datetime | None, now: datetime | None = None) -> str:
    """Short "5 min ago" style label for `when`."""
    if when is None:
        return t(lang, "status.never")
    seconds = ((now or datetime.now(UTC)) - when).total_seconds()
    if seconds < 60:
        return t(lang, "time.just_now")
    minutes = int(seconds // 60)
    if minutes < 60:
        return t(lang, "time.minutes_ago", n=minutes)
    hours = minutes // 60
    if hours < 24:
        return t(lang, "time.hours_ago", n=hours)
    return t(lang, "time.days_ago", n=hours // 24)


def format_number(lang: str, value: int) -> str:
    """Thousands grouped per language: "2,340" (en) or "2.340" (it)."""
    grouped = f"{value:,}"
    return grouped.replace(",", ".") if lang == "it" else grouped


def format_date(lang: str, when: datetime | None) -> str:
    """"12 dic 2026" (it) or "Dec 12, 2026" (en), in the UTC date; "—" when unknown."""
    if when is None:
        return "—"
    when = when.astimezone(UTC)
    month = _MONTHS.get(lang, _MONTHS[DEFAULT_LANG])[when.month - 1]
    if lang == "it":
        return f"{when.day} {month} {when.year}"
    return f"{month} {when.day}, {when.year}"
