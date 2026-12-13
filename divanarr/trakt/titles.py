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
    """The default order (folded title, kind, id); `sort_titles` uses it as the tie-break."""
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


SORTS = ("title", "kind", "year", "seen")  # plus "acc<id>" for each account
ACCOUNT_SORT = "acc"


def filter_titles(
    titles: list[RuleTitle],
    *,
    kind: str = "",
    q: str = "",
    year_from: int | None = None,
    year_to: int | None = None,
    seen_days: int | None = None,
    account_states: Mapping[int, bool] | None = None,
    unassigned: bool = False,
    rules: Mapping[int, Rules],
    defaults: Mapping[int, Defaults],
    enabled: set[int],
    now: datetime,
) -> list[RuleTitle]:
    """Every filter given, applied together; `rules` and `defaults` are per account id.

    kind: movie|show (anything else keeps both). q: folded substring of the title.
    year_from/year_to: inclusive; a title without a year never matches a year bound.
    seen_days: first seen within that many days of `now`.
    account_states: account id -> True (the account receives it) or False (it does not).
    unassigned: no enabled account would receive the title.
    An account missing from `defaults` uses `INITIAL_DEFAULTS`.
    """
    def gets(account: int, t: RuleTitle) -> bool:
        return receives(
            t.kind, t.tokens, rules.get(account, {}), defaults.get(account, INITIAL_DEFAULTS)
        )

    needle = fold(q.strip())
    since = now - timedelta(days=seen_days) if seen_days is not None else None
    states = dict(account_states or {})
    out: list[RuleTitle] = []
    for t in titles:
        if kind in ("movie", "show") and t.kind != kind:
            continue
        if needle and needle not in fold(t.title):
            continue
        if year_from is not None and (t.year is None or t.year < year_from):
            continue
        if year_to is not None and (t.year is None or t.year > year_to):
            continue
        if since is not None and (t.first_seen is None or t.first_seen < since):
            continue
        if any(gets(a, t) != want for a, want in states.items()):
            continue
        if unassigned and any(gets(a, t) for a in enabled):
            continue
        out.append(t)
    return out


def sort_titles(
    titles: list[RuleTitle],
    sort: str,
    dir: str,
    rules: Mapping[int, Rules],
    defaults_by_account: Mapping[int, Defaults],
) -> list[RuleTitle]:
    """`titles` ordered by one column; ties always break on title then id, ascending.

    sort: title|kind|year|seen|acc<id> (anything else sorts by title). dir: asc|desc.
    A title without a year or a first-seen date goes last either way.
    acc<id> sorts on the account's effective state, Send before Block when ascending.
    """
    rows = sorted(titles, key=sort_key)
    reverse = dir == "desc"
    if sort == "kind":
        return sorted(rows, key=lambda t: t.kind, reverse=reverse)
    if sort in ("year", "seen"):
        value = (lambda t: t.year) if sort == "year" else (lambda t: t.first_seen)
        known = [t for t in rows if value(t) is not None]
        missing = [t for t in rows if value(t) is None]
        return sorted(known, key=value, reverse=reverse) + missing  # type: ignore[arg-type, return-value]
    if sort.startswith(ACCOUNT_SORT):
        account = sort[len(ACCOUNT_SORT):]
        if account.isascii() and account.isdecimal() and int(account) in defaults_by_account:
            a = int(account)
            got = {
                id(t): receives(t.kind, t.tokens, rules.get(a, {}), defaults_by_account[a])
                for t in rows
            }
            return sorted(rows, key=lambda t: not got[id(t)], reverse=reverse)
    return sorted(rows, key=lambda t: fold(t.title), reverse=reverse)
