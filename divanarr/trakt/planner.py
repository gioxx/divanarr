"""Pure Trakt sync planner: decides what each Trakt account receives.

No I/O here. Every datetime is UTC-aware and `now` is injected.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from divanarr.keys import TitleIndex, episode_key
from divanarr.models import (
    ExternalIds,
    MediaKind,
    Play,
    WatchFact,
    _valid_imdb,
    _valid_positive_int,
)

if TYPE_CHECKING:  # the store module does I/O; only its types are needed here
    from divanarr.trakt.store import SentEntry, TraktAccount

# Mirrors divanarr.sources.tracearr.ACCOUNT_PREFIX, which cannot be imported
# here without pulling in httpx. A test keeps the two in step.
TRACEARR_PREFIX = "tracearr:"
TRACEARR = "tracearr"
LAST = "_last"
EXCLUDED = "_excluded"


@dataclass
class Candidate:
    kind: MediaKind
    title: str
    show_title: str | None
    tokens: frozenset[str]
    ids: ExternalIds
    season: int | None
    episode: int | None
    watched_at: datetime
    counts: dict[str, int]
    ledger_id: int | None


@dataclass
class Plan:
    send: list[Candidate] = field(default_factory=list)
    count_updates: list[tuple[int, dict[str, int]]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class _Obs:
    """One fact or one watched play, attributed to a source account and family."""

    account: str
    family: str
    kind: MediaKind
    ids: ExternalIds
    title: str
    show_title: str | None
    season: int | None
    episode: int | None
    date: datetime | None
    count: int
    is_play: bool


def _namespace(kind: MediaKind) -> Literal["movie", "show"]:
    return "movie" if kind == "movie" else "show"


def _display(kind: MediaKind, title: str, show_title: str | None, season, episode) -> str:
    if kind == "movie":
        return title
    name = show_title or title
    if season is None or episode is None:
        return name
    return f"{name} S{season:02d}E{episode:02d}"


def _observations(
    facts: list[WatchFact], plays: list[Play], account_sources: dict[str, str]
) -> list[_Obs]:
    out: list[_Obs] = []
    for f in facts:
        family = account_sources.get(f.account_id)
        if family is None:
            continue
        out.append(
            _Obs(
                account=f.account_id,
                family=family,
                kind=f.kind,
                ids=f.ids,
                title=f.title,
                show_title=f.show_title,
                season=f.season,
                episode=f.episode,
                date=f.watched_at,
                count=max(f.play_count, 1),  # a fact exists only for a watched title
                is_play=False,
            )
        )
    for p in plays:
        acct = TRACEARR_PREFIX + p.tracearr_user_id
        family = account_sources.get(acct)
        if not p.watched or family is None:
            continue
        out.append(
            _Obs(
                account=acct,
                family=family,
                kind=p.kind,
                ids=p.ids,
                title=p.title,
                show_title=p.show_title,
                season=p.season,
                episode=p.episode,
                date=p.stopped_at,
                count=1,
                is_play=True,
            )
        )
    return out


def _family_counts(group: list[_Obs]) -> dict[str, int]:
    """Per family: max over its accounts of max(fact play_count, watched plays)."""
    fact_max: dict[str, int] = defaultdict(int)
    play_count: dict[str, int] = defaultdict(int)
    family_of: dict[str, str] = {}
    for o in group:
        family_of[o.account] = o.family
        if o.is_play:
            play_count[o.account] += 1
        else:
            fact_max[o.account] = max(fact_max[o.account], o.count)
    counts: dict[str, int] = {}
    for acct, family in family_of.items():
        n = max(fact_max.get(acct, 0), play_count.get(acct, 0))
        counts[family] = max(counts.get(family, 0), n)
    return counts


def _family_dates(group: list[_Obs], family: str) -> list[datetime]:
    """Dates for a family, newest first. Tracearr prefers play stopped_at."""
    if family == TRACEARR:
        stopped = [o.date for o in group if o.is_play and o.date is not None]
        if stopped:
            return sorted(stopped, reverse=True)
    return sorted(
        (o.date for o in group if o.family == family and not o.is_play and o.date is not None),
        reverse=True,
    )


def _merged_ids(group: list[_Obs]) -> ExternalIds:
    ordered = sorted(group, key=lambda o: (o.is_play, o.account))
    tmdb = next((o.ids.tmdb for o in ordered if _valid_positive_int(o.ids.tmdb)), None)
    imdb = next((o.ids.imdb for o in ordered if _valid_imdb(o.ids.imdb)), None)
    tvdb = next((o.ids.tvdb for o in ordered if _valid_positive_int(o.ids.tvdb)), None)
    return ExternalIds(tmdb=tmdb, imdb=imdb, tvdb=tvdb)


def _send_allowed(
    kind: MediaKind, tokens: frozenset[str], rules: dict[tuple[str, str], bool]
) -> bool:
    rule_kind = _namespace(kind)
    found = [rules[(rule_kind, t)] for t in sorted(tokens) if (rule_kind, t) in rules]
    if not found:
        return kind == "movie"
    return all(found)  # on conflict, block wins


def _first_send_date(
    group: list[_Obs], counts: dict[str, int], now: datetime
) -> tuple[datetime, str]:
    stopped = [o.date for o in group if o.is_play and o.date is not None]
    if stopped:
        return min(stopped), TRACEARR
    dated = [o for o in group if not o.is_play and o.date is not None]
    if dated:
        oldest = min(dated, key=lambda o: (o.date, o.family))
        return oldest.date, oldest.family  # type: ignore[return-value]
    family = min(counts, key=lambda f: (-counts[f], f))
    return now, family


def _match(entries: list[SentEntry], kind: MediaKind, tokens, season, episode):
    matches = [
        e
        for e in entries
        if e.kind == kind
        and e.tokens & tokens
        and (kind == "movie" or (e.season == season and e.episode == episode))
    ]
    return max(matches, key=lambda e: e.sent_at) if matches else None


def plan_account(
    account: TraktAccount,
    facts: list[WatchFact],
    plays: list[Play],
    account_sources: dict[str, str],
    rules: dict[tuple[str, str], bool],
    sent: list[SentEntry],
    mirror_window: timedelta,
    now: datetime,
    mode: Literal["auto", "backlog"],
) -> Plan:
    observations = _observations(facts, plays, account_sources)

    indexes = {"movie": TitleIndex(), "show": TitleIndex()}
    for o in observations:
        indexes[_namespace(o.kind)].add(o.ids, _namespace(o.kind))
    for index in indexes.values():
        index.freeze()

    groups: dict[tuple[str, str], list[_Obs]] = defaultdict(list)
    no_ids: set[str] = set()
    for o in observations:
        ns = _namespace(o.kind)
        tid = indexes[ns].title_id(o.ids, ns)
        if tid is None:
            no_ids.add(_display(o.kind, o.title, o.show_title, o.season, o.episode))
            continue
        if o.kind == "movie":
            groups[(o.kind, tid)].append(o)
        elif o.season is not None and o.episode is not None:
            groups[(o.kind, episode_key(tid, o.season, o.episode))].append(o)

    plan = Plan()
    named: set[str] = set()
    for (kind, _key), group in sorted(groups.items()):
        ns = _namespace(kind)  # type: ignore[arg-type]
        head = min(group, key=lambda o: (o.is_play, o.account))
        title = head.title
        show_title = next((o.show_title for o in group if o.show_title), None)
        season, episode = head.season, head.episode
        name = _display(head.kind, title, show_title, season, episode)
        named.add(name)
        tokens = frozenset(t for o in group for t in o.ids.tokens(ns))

        if not _send_allowed(head.kind, tokens, rules):
            plan.skipped.append((name, "rule"))
            continue

        counts = _family_counts(group)

        def candidate(when: datetime, cand_counts: dict, ledger_id: int | None) -> Candidate:
            return Candidate(
                kind=head.kind,
                title=title,
                show_title=show_title if head.kind == "episode" else None,
                tokens=tokens,
                ids=_merged_ids(group),
                season=season,
                episode=episode,
                watched_at=when,
                counts=dict(cand_counts),
                ledger_id=ledger_id,
            )

        entry = _match(sent, head.kind, tokens, season, episode)
        if entry is None:
            when, last = _first_send_date(group, counts, now)
            first = candidate(when, {**counts, LAST: last}, None)
            before = when < account.baseline_at
            if mode == "backlog":
                if before:
                    plan.send.append(first)
            elif before:
                plan.skipped.append((name, "before_baseline"))
            else:
                plan.send.append(first)
            continue

        if mode == "backlog":
            continue

        old = entry.counts
        grown = {
            f: n - int(old.get(f, 0)) for f, n in counts.items() if n - int(old.get(f, 0)) > 0
        }
        if not grown:
            continue

        def rank(f: str) -> tuple:
            dates = _family_dates(group, f)
            newest = dates[0].timestamp() if dates else float("-inf")
            return (f != TRACEARR or not dates, -grown[f], -newest, f)

        primary = min(grown, key=rank)
        new_counts: dict = dict(old)
        for f, n in counts.items():
            new_counts[f] = max(int(old.get(f, 0)), n)
        new_counts[LAST] = primary
        if entry.id is None:  # ledger rows always carry an id; never guess one
            continue
        plan.count_updates.append((entry.id, new_counts))

        if EXCLUDED in old:
            continue
        last = old.get(LAST)
        if all(f != last for f in grown) and now - entry.sent_at <= mirror_window:
            continue  # a mirror of the last update: counts recorded, nothing sent

        dates = _family_dates(group, primary) or sorted(
            (o.date for o in group if o.date is not None), reverse=True
        )
        for i in range(max(grown.values())):
            when = dates[i] if i < len(dates) else (dates[0] if dates else now)
            plan.send.append(candidate(when, new_counts, entry.id))

    plan.skipped.extend((n, "no_ids") for n in sorted(no_ids - named))
    plan.send.sort(key=lambda c: (c.watched_at, c.title))
    return plan


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _ids_json(ids: ExternalIds) -> dict[str, int | str]:
    out: dict[str, int | str] = {}
    tmdb = _valid_positive_int(ids.tmdb)
    if tmdb is not None:
        out["tmdb"] = tmdb
    imdb = _valid_imdb(ids.imdb)
    if imdb is not None:
        out["imdb"] = imdb
    tvdb = _valid_positive_int(ids.tvdb)
    if tvdb is not None:
        out["tvdb"] = tvdb
    return out


def payload(cands: list[Candidate]) -> dict:
    """Build the POST /sync/history body. Episodes always use the show form."""
    movies: list[dict] = []
    shows: dict[tuple, dict[int, list[dict]]] = {}
    show_ids: dict[tuple, dict] = {}
    for c in cands:
        ids = _ids_json(c.ids)
        if not ids:
            continue
        if c.kind == "movie":
            movies.append({"ids": ids, "watched_at": _iso(c.watched_at)})
            continue
        if c.season is None or c.episode is None:
            continue
        key = tuple(sorted(ids.items()))
        show_ids.setdefault(key, ids)
        seasons = shows.setdefault(key, {})
        seasons.setdefault(c.season, []).append(
            {"number": c.episode, "watched_at": _iso(c.watched_at)}
        )
    body: dict = {}
    if movies:
        body["movies"] = movies
    if shows:
        body["shows"] = [
            {
                "ids": show_ids[key],
                "seasons": [
                    {"number": number, "episodes": episodes}
                    for number, episodes in seasons.items()
                ],
            }
            for key, seasons in shows.items()
        ]
    return body
