"""The titles a Trakt rule can name: the source people's movies and shows.

Pure functions, no I/O. A title is one group of the same `TitleIndex` the planner
builds (movies in the "movie" namespace, shows, from their episodes' ids, in the
"show" namespace). A rule is stored under every token of its title, so a rule
written here is found by the planner whichever id a source reports.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from divanarr.keys import TitleIndex
from divanarr.library import LibraryIndex
from divanarr.models import ExternalIds, Play, WatchFact
from divanarr.trakt.planner import INITIAL_DEFAULTS, TRACEARR_PREFIX, Defaults, send_allowed
from divanarr.web.text import fold

NEW_WINDOW = timedelta(days=14)

RuleKind = Literal["movie", "show"]
RuleState = Literal["send", "block", "default"]
Rules = dict[tuple[str, str], bool]


@dataclass(frozen=True)
class RuleTitle:
    title_id: str
    kind: RuleKind
    title: str
    year: int | None
    poster: str | None
    tokens: frozenset[str]
    first_seen: datetime | None  # oldest fact watched_at or play stopped_at


@dataclass
class _Seen:
    kind: RuleKind
    ids: ExternalIds
    name: str
    year: int | None
    poster: str | None
    when: datetime | None


def _seen(
    facts: list[WatchFact], plays: list[Play], account_sources: dict[str, str]
) -> list[_Seen]:
    out: list[_Seen] = []
    for f in facts:
        if f.account_id not in account_sources:
            continue
        kind: RuleKind = "movie" if f.kind == "movie" else "show"
        name = f.title if kind == "movie" else (f.show_title or f.title)
        out.append(_Seen(kind, f.ids, name, f.year, f.poster, f.watched_at))
    for p in plays:
        if not p.watched or TRACEARR_PREFIX + p.tracearr_user_id not in account_sources:
            continue
        kind = "movie" if p.kind == "movie" else "show"
        name = p.title if kind == "movie" else (p.show_title or p.title)
        out.append(_Seen(kind, p.ids, name, p.year, None, p.stopped_at))
    return out


def list_titles(
    facts: list[WatchFact], plays: list[Play], account_sources: dict[str, str]
) -> list[RuleTitle]:
    """Every title with at least one id, alphabetical. Titles without ids cannot carry a rule."""
    seen = _seen(facts, plays, account_sources)
    indexes = {"movie": TitleIndex(), "show": TitleIndex()}
    for s in seen:
        indexes[s.kind].add(s.ids, s.kind)
    for index in indexes.values():
        index.freeze()
    groups: dict[tuple[str, str], list[_Seen]] = defaultdict(list)
    for s in seen:
        title_id = indexes[s.kind].title_id(s.ids, s.kind)
        if title_id is not None:
            groups[(s.kind, title_id)].append(s)
    rows: list[RuleTitle] = []
    for (kind, title_id), group in groups.items():
        names = Counter(s.name for s in group)
        years = [s.year for s in group if s.year is not None]
        dates = [s.when for s in group if s.when is not None]
        rows.append(
            RuleTitle(
                title_id=title_id,
                kind=kind,  # type: ignore[arg-type]
                title=min(names, key=lambda n: (-names[n], n)),
                year=min(years) if years else None,
                poster=next((s.poster for s in group if s.poster), None),
                tokens=frozenset(t for s in group for t in s.ids.tokens(kind)),  # type: ignore[arg-type]
                first_seen=min(dates) if dates else None,
            )
        )
    rows.sort(key=sort_key)
    return rows


def sort_key(title: RuleTitle) -> tuple[str, str, str]:
    """The order of `list_titles`; a page continues strictly after the last row's key."""
    return (fold(title.title), title.kind, title.title_id)


def filter_in_library(titles: list[RuleTitle], library: LibraryIndex) -> list[RuleTitle]:
    """The titles a media server still holds; titles without tokens are kept."""
    return [t for t in titles if library.has_tokens(t.kind, t.tokens)]


def tokens_of(titles: list[RuleTitle], kind: str, title_id: str) -> frozenset[str] | None:
    """The full token set of the title the UI named, or None when it is not listed."""
    for row in titles:
        if row.kind == kind and row.title_id == title_id:
            return row.tokens
    return None


def rule_state(kind: str, tokens: frozenset[str], rules: Rules) -> RuleState:
    """The explicit rule on a title; on conflicting tokens block wins, as in the planner."""
    found = [rules[(kind, t)] for t in sorted(tokens) if (kind, t) in rules]
    if not found:
        return "default"
    return "send" if all(found) else "block"


def receives(kind: str, tokens: frozenset[str], rules: Rules, defaults: Defaults) -> bool:
    """Whether the account would be sent the title: the rule, else the account default."""
    return send_allowed("movie" if kind == "movie" else "episode", tokens, rules, defaults)


effective = receives  # the Send/Block state a rule control shows


def letter_of(title: str) -> str:
    """A-Z by the first letter or digit of the folded title, "#" for digits and the rest."""
    for ch in fold(title):
        if ch.isalnum():
            return ch.upper() if "a" <= ch <= "z" else "#"
    return "#"


def filter_titles(
    titles: list[RuleTitle],
    *,
    kind: str,
    mode: str,
    account_id: int | None,
    letter: str = "",
    q: str = "",
    rules: dict[int, Rules],
    defaults: Mapping[int, Defaults],
    enabled: set[int],
    now: datetime,
) -> list[RuleTitle]:
    """`kind` all|movie|show; `mode` all|unassigned|new; `rules`, `defaults` per account id.

    An account missing from `defaults` uses `INITIAL_DEFAULTS`.

    unassigned: no enabled account would receive the title.
    new: first seen within `NEW_WINDOW` and no explicit rule on any account.
    """
    def gets(account: int, t: RuleTitle) -> bool:
        return receives(
            t.kind, t.tokens, rules.get(account, {}), defaults.get(account, INITIAL_DEFAULTS)
        )

    needle = fold(q.strip())
    out: list[RuleTitle] = []
    for t in titles:
        if kind in ("movie", "show") and t.kind != kind:
            continue
        if letter and letter_of(t.title) != letter:
            continue
        if needle and needle not in fold(t.title):
            continue
        if account_id is not None and not gets(account_id, t):
            continue
        if mode == "unassigned" and any(gets(a, t) for a in enabled):
            continue
        if mode == "new":
            if t.first_seen is None or now - t.first_seen > NEW_WINDOW:
                continue
            if any(rule_state(t.kind, t.tokens, r) != "default" for r in rules.values()):
                continue
        out.append(t)
    return out
