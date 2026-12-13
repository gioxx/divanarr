from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from divanarr.db import Repo
from divanarr.keys import TitleIndex
from divanarr.library import LibraryIndex
from divanarr.models import SeasonInfo, SourceAccount, WatchFact
from divanarr.people import PeopleService

_DIRECT = ("jellyfin", "plex")


@dataclass(frozen=True)
class MovieRow:
    title_id: str
    title: str
    year: int | None
    runtime_minutes: int | None
    rating: float | None
    poster: str | None
    plays: dict[int, int]
    last_watched_at: datetime | None


@dataclass(frozen=True)
class SeasonRow:
    show_title_id: str
    show_title: str
    season: int
    episode_count: int
    runtime_minutes: int | None
    poster: str | None
    last_watched_at: datetime | None


@dataclass(frozen=True)
class HistoryItem:
    kind: Literal["movie", "show"]
    title_id: str | None
    title: str
    year: int | None
    poster: str | None
    last_watched_at: datetime | None
    episodes_watched: int
    sources: frozenset[str]


@dataclass(frozen=True)
class EpisodeRow:
    season: int
    episode: int
    title: str
    watched_at: datetime | None
    sources: frozenset[str]


@dataclass(frozen=True)
class _F:
    """A fact together with the person and source account it belongs to."""

    fact: WatchFact
    person: int
    source: str
    direct: bool


def _noid_present(facts: list[_F]) -> bool:
    """A title without ids is confirmed only by a server that lists library items."""
    return any(f.source != "tracearr" for f in facts)


def _latest(values) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _earliest(values) -> datetime | None:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def _pref(f: _F) -> tuple:
    return (not f.direct, f.fact.poster is None, f.fact.account_id)


def _best(facts: list[_F]) -> _F:
    return min(facts, key=_pref)


def _first_not_none(facts: list[_F], attr: str):
    for f in sorted(facts, key=_pref):
        value = getattr(f.fact, attr)
        if value is not None:
            return value
    return None


def _desc_key(value: datetime | None) -> float:
    return -value.timestamp() if value is not None else float("inf")


class Catalog:
    def __init__(
        self,
        *,
        person_ids: set[int],
        movies: dict[str, dict[int, list[_F]]],
        shows: dict[int, dict[str, dict[tuple[int, int], list[_F]]]],
        show_facts: dict[str, list[_F]],
        seasons: dict[tuple[str, int], SeasonInfo],
        people_facts: dict[int, list[_F]],
        noid_movies: dict[int, dict[tuple[str, int | None], list[_F]]],
        noid_shows: dict[int, dict[str, list[_F]]],
        without_ids: list[tuple[str, str]],
        built_at: datetime,
        library: LibraryIndex | None = None,
        movie_tokens: dict[str, frozenset[str]] | None = None,
        show_tokens: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self._person_ids = person_ids
        self._movies = movies
        self._shows = shows
        self._show_facts = show_facts
        self._seasons = seasons
        self._people_facts = people_facts
        self._noid_movies = noid_movies
        self._noid_shows = noid_shows
        self._without_ids = without_ids
        self.built_at = built_at
        self.library = library
        # Every id token known for a title group, so the library matches on the whole group.
        self._movie_tokens = movie_tokens or {}
        self._show_tokens = show_tokens or {}

    def people_without_facts(self, person_ids: list[int]) -> list[int]:
        return sorted({p for p in person_ids if not self._people_facts.get(p)})

    def _comparable(self, person_ids: list[int]) -> set[int] | None:
        selected = set(person_ids)
        if not selected or self.people_without_facts(person_ids):
            return None
        return selected

    def _movie_present(self, title_id: str) -> bool:
        assert self.library is not None
        return self.library.has_tokens("movie", self._movie_tokens.get(title_id, ()))

    def _show_present(self, show_id: str) -> bool:
        assert self.library is not None
        return self.library.has_tokens("show", self._show_tokens.get(show_id, ()))

    def _season_present(self, show_id: str, season: int) -> bool:
        assert self.library is not None
        return self.library.has_season_tokens(self._show_tokens.get(show_id, ()), season)

    def _episodes_present(
        self, show_id: str, eps: dict[tuple[int, int], list[_F]]
    ) -> dict[tuple[int, int], list[_F]]:
        assert self.library is not None
        tokens = self._show_tokens.get(show_id, frozenset())
        return {
            (season, episode): facts
            for (season, episode), facts in eps.items()
            if self.library.has_episode_tokens(tokens, season, episode)
        }

    def movies_watched_by_all(
        self, person_ids: list[int], *, in_library_only: bool = False
    ) -> list[MovieRow]:
        filtering = in_library_only and self.library is not None
        selected = self._comparable(person_ids)
        if selected is None:
            return []
        rows: list[MovieRow] = []
        for title_id, by_person in self._movies.items():
            if not selected <= by_person.keys():
                continue
            if filtering and not self._movie_present(title_id):
                continue
            all_facts = [f for facts in by_person.values() for f in facts]
            chosen = _best(all_facts)
            rows.append(
                MovieRow(
                    title_id=title_id,
                    title=chosen.fact.title,
                    year=chosen.fact.year,
                    runtime_minutes=_first_not_none(all_facts, "runtime_minutes"),
                    rating=_first_not_none(all_facts, "rating"),
                    poster=_first_not_none(all_facts, "poster"),
                    plays={
                        p: max(f.fact.play_count for f in by_person[p]) for p in selected
                    },
                    last_watched_at=_latest(
                        f.fact.watched_at for p in selected for f in by_person[p]
                    ),
                )
            )
        rows.sort(key=lambda r: (_desc_key(r.last_watched_at), r.title.casefold(), r.title_id))
        return rows

    def seasons_complete_for_all(
        self, person_ids: list[int], *, in_library_only: bool = False
    ) -> list[SeasonRow]:
        filtering = in_library_only and self.library is not None
        selected = self._comparable(person_ids)
        if selected is None:
            return []
        rows: list[SeasonRow] = []
        for (show_id, season), info in self._seasons.items():
            if season <= 0 or info.episode_count <= 0:
                continue
            if filtering and not self._season_present(show_id, season):
                continue
            per_person: list[dict[tuple[int, int], list[_F]]] = []
            complete = True
            for p in selected:
                eps = {
                    key: facts
                    for key, facts in self._shows.get(p, {}).get(show_id, {}).items()
                    if key[0] == season
                }
                if len(eps) < info.episode_count:
                    complete = False
                    break
                per_person.append(eps)
            if not complete:
                continue
            episodes: dict[int, list[_F]] = defaultdict(list)
            for eps in per_person:
                for (_, ep), facts in eps.items():
                    episodes[ep].extend(facts)
            runtimes = [_first_not_none(facts, "runtime_minutes") for facts in episodes.values()]
            runtime = None if any(r is None for r in runtimes) else sum(runtimes)
            all_facts = [f for facts in episodes.values() for f in facts]
            show_title = _best(all_facts).fact.show_title or info.show_title
            rows.append(
                SeasonRow(
                    show_title_id=show_id,
                    show_title=info.show_title or show_title,
                    season=season,
                    episode_count=info.episode_count,
                    runtime_minutes=runtime,
                    poster=info.poster or _first_not_none(all_facts, "poster"),
                    last_watched_at=_latest(f.fact.watched_at for f in all_facts),
                )
            )
        rows.sort(
            key=lambda r: (_desc_key(r.last_watched_at), r.show_title.casefold(), r.season)
        )
        return rows

    def history(self, person_id: int, *, in_library_only: bool = False) -> list[HistoryItem]:
        filtering = in_library_only and self.library is not None
        items: list[HistoryItem] = []
        movies_by_id: dict[str, list[_F]] = {
            tid: by_person[person_id]
            for tid, by_person in self._movies.items()
            if person_id in by_person
        }
        for tid, mine in movies_by_id.items():
            if filtering and not self._movie_present(tid):
                continue
            everyone = [f for facts in self._movies[tid].values() for f in facts]
            chosen = _best(everyone)
            items.append(
                HistoryItem(
                    kind="movie",
                    title_id=tid,
                    title=chosen.fact.title,
                    year=chosen.fact.year,
                    poster=_first_not_none(everyone, "poster"),
                    last_watched_at=_latest(f.fact.watched_at for f in mine),
                    episodes_watched=0,
                    sources=frozenset(f.source for f in mine),
                )
            )
        for (title, year), mine in self._noid_movies.get(person_id, {}).items():
            if filtering and not _noid_present(mine):
                continue
            items.append(
                HistoryItem(
                    kind="movie",
                    title_id=None,
                    title=title,
                    year=year,
                    poster=_first_not_none(mine, "poster"),
                    last_watched_at=_latest(f.fact.watched_at for f in mine),
                    episodes_watched=0,
                    sources=frozenset(f.source for f in mine),
                )
            )
        for show_id, eps in self._shows.get(person_id, {}).items():
            if filtering:
                if not self._show_present(show_id):
                    continue
                eps = self._episodes_present(show_id, eps)
                if not eps:
                    continue
            mine = [f for facts in eps.values() for f in facts]
            everyone = self._show_facts[show_id]
            items.append(
                HistoryItem(
                    kind="show",
                    title_id=show_id,
                    title=_best(everyone).fact.show_title or _best(everyone).fact.title,
                    year=None,
                    poster=_first_not_none(everyone, "poster"),
                    last_watched_at=_latest(f.fact.watched_at for f in mine),
                    episodes_watched=len(eps),
                    sources=frozenset(f.source for f in mine),
                )
            )
        for show_title, mine in self._noid_shows.get(person_id, {}).items():
            if filtering and not _noid_present(mine):
                continue
            items.append(
                HistoryItem(
                    kind="show",
                    title_id=None,
                    title=show_title,
                    year=None,
                    poster=_first_not_none(mine, "poster"),
                    last_watched_at=_latest(f.fact.watched_at for f in mine),
                    episodes_watched=len({(f.fact.season, f.fact.episode) for f in mine}),
                    sources=frozenset(f.source for f in mine),
                )
            )
        items.sort(key=lambda i: (_desc_key(i.last_watched_at), i.title.casefold()))
        return items

    def show_episodes(
        self, person_id: int, show_title_id: str, *, in_library_only: bool = False
    ) -> list[EpisodeRow]:
        eps = self._shows.get(person_id, {}).get(show_title_id, {})
        if in_library_only and self.library is not None:
            eps = self._episodes_present(show_title_id, eps)
        rows = [
            EpisodeRow(
                season=season,
                episode=episode,
                title=_best(facts).fact.title,
                watched_at=_earliest(f.fact.watched_at for f in facts),
                sources=frozenset(f.source for f in facts),
            )
            for (season, episode), facts in eps.items()
        ]
        rows.sort(key=lambda r: (r.season, r.episode))
        return rows

    def titles_without_ids(self) -> list[tuple[str, str]]:
        return list(self._without_ids)


def build_catalog(
    repo: Repo, people: PeopleService, *, library_sources: Iterable[str] = ()
) -> Catalog:
    wanted = set(library_sources)
    with repo.lock:  # one consistent snapshot of people, facts, seasons and inventory
        everyone = people.list()
        facts = repo.all_facts()
        seasons_in = repo.all_seasons()
        stored = repo.library_sources()
        # Hide nothing unless every library source has delivered its inventory.
        library_rows = repo.library_rows() if wanted and wanted <= stored.keys() else None
    library = None if library_rows is None else LibraryIndex.from_rows(library_rows)
    owner: dict[str, tuple[int, SourceAccount]] = {}
    for person in everyone:
        for account in person.accounts:
            owner[account.id] = (person.id, account)

    movie_index, show_index = TitleIndex(), TitleIndex()
    owned: list[_F] = []
    for fact in facts:
        entry = owner.get(fact.account_id)
        if entry is None:
            continue
        person_id, account = entry
        owned.append(_F(fact, person_id, account.source, account.direct))
        if fact.kind == "movie":
            movie_index.add(fact.ids, "movie")
        else:
            show_index.add(fact.ids, "show")
    for info in seasons_in:
        show_index.add(info.show_ids, "show")
    movie_index.freeze()
    show_index.freeze()

    movies: dict[str, dict[int, list[_F]]] = defaultdict(lambda: defaultdict(list))
    shows: dict[int, dict[str, dict[tuple[int, int], list[_F]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    show_facts: dict[str, list[_F]] = defaultdict(list)
    people_facts: dict[int, list[_F]] = defaultdict(list)
    noid_movies: dict[int, dict[tuple[str, int | None], list[_F]]] = defaultdict(
        lambda: defaultdict(list)
    )
    noid_shows: dict[int, dict[str, list[_F]]] = defaultdict(lambda: defaultdict(list))
    without: set[tuple[str, str]] = set()

    for f in owned:
        fact = f.fact
        people_facts[f.person].append(f)
        if fact.kind == "movie":
            tid = movie_index.title_id(fact.ids, "movie")
            if tid is None:
                noid_movies[f.person][(fact.title, fact.year)].append(f)
                without.add((fact.title, fact.account_id))
            else:
                movies[tid][f.person].append(f)
        else:
            show_title = fact.show_title or fact.title
            tid = show_index.title_id(fact.ids, "show")
            if tid is None:
                noid_shows[f.person][show_title].append(f)
                without.add((show_title, fact.account_id))
            elif fact.season is not None and fact.episode is not None:
                shows[f.person][tid][(fact.season, fact.episode)].append(f)
                show_facts[tid].append(f)

    by_key: dict[tuple[str, int], list[SeasonInfo]] = defaultdict(list)
    for info in seasons_in:
        tid = show_index.title_id(info.show_ids, "show")
        if tid is not None:
            by_key[(tid, info.season)].append(info)
    movie_tokens = {
        tid: frozenset().union(
            *(f.fact.ids.tokens("movie") for facts in by_person.values() for f in facts)
        )
        for tid, by_person in movies.items()
    }
    show_token_sets: dict[str, set[str]] = defaultdict(set)
    for tid, group in show_facts.items():
        for f in group:
            show_token_sets[tid] |= f.fact.ids.tokens("show")
    for (tid, _), infos in by_key.items():
        for info in infos:
            show_token_sets[tid] |= info.show_ids.tokens("show")
    show_tokens = {tid: frozenset(tokens) for tid, tokens in show_token_sets.items()}

    seasons: dict[tuple[str, int], SeasonInfo] = {}
    for key, infos in by_key.items():
        direct = [i for i in infos if i.source in _DIRECT]
        pool = direct or infos
        seasons[key] = min(
            pool, key=lambda i: (-i.episode_count, i.poster is None, i.source)
        )

    return Catalog(
        person_ids={p.id for p in everyone},
        movies=movies,
        shows=shows,
        show_facts=show_facts,
        seasons=seasons,
        people_facts=people_facts,
        noid_movies=noid_movies,
        noid_shows=noid_shows,
        without_ids=sorted(without),
        built_at=datetime.now(timezone.utc),
        library=library,
        movie_tokens=movie_tokens,
        show_tokens=show_tokens,
    )
