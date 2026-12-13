from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from divanarr.models import ExternalIds


@dataclass(frozen=True)
class LibraryItem:
    """One title held by a media server. Episodes carry the show's ids, like a WatchFact."""

    kind: Literal["movie", "episode"]
    ids: ExternalIds
    season: int | None = None
    episode: int | None = None


class LibraryIndex:
    """Token lookup over the inventory. Ids with no tokens are never reported missing."""

    def __init__(self) -> None:
        self._movies: set[str] = set()
        self._shows: set[str] = set()
        self._seasons: set[tuple[str, int]] = set()
        self._episodes: set[tuple[str, int, int]] = set()

    @classmethod
    def from_items(cls, items: Iterable[LibraryItem]) -> LibraryIndex:
        index = cls()
        for item in items:
            kind = "movie" if item.kind == "movie" else "show"
            index._add(kind, item.ids.tokens(kind), item.season, item.episode)
        return index

    @classmethod
    def from_rows(
        cls, rows: Iterable[tuple[str, str, int | None, int | None]]
    ) -> LibraryIndex:
        """Build from raw (kind, ids JSON, season, episode) rows, parsing each ids value once."""
        index = cls()
        parsed: dict[tuple[str, str], frozenset[str]] = {}
        for item_kind, ids_json, season, episode in rows:
            kind = "movie" if item_kind == "movie" else "show"
            tokens = parsed.get((kind, ids_json))
            if tokens is None:
                tokens = ExternalIds.from_json(ids_json).tokens(kind)
                parsed[(kind, ids_json)] = tokens
            index._add(kind, tokens, season, episode)
        return index

    def _add(
        self,
        kind: Literal["movie", "show"],
        tokens: frozenset[str],
        season: int | None,
        episode: int | None,
    ) -> None:
        if kind == "movie":
            self._movies |= tokens
            return
        self._shows |= tokens
        # Episodes without a season or episode number skip the season and episode sets.
        if season is None:
            return
        for token in tokens:
            self._seasons.add((token, season))
            if episode is not None:
                self._episodes.add((token, season, episode))

    def has_movie(self, ids: ExternalIds) -> bool:
        tokens = ids.tokens("movie")
        return not tokens or not tokens.isdisjoint(self._movies)

    def has_show(self, ids: ExternalIds) -> bool:
        tokens = ids.tokens("show")
        return not tokens or not tokens.isdisjoint(self._shows)

    def has_season(self, ids: ExternalIds, season: int) -> bool:
        tokens = ids.tokens("show")
        return not tokens or any((t, season) in self._seasons for t in tokens)

    def has_episode(self, ids: ExternalIds, season: int, episode: int) -> bool:
        tokens = ids.tokens("show")
        return not tokens or any((t, season, episode) in self._episodes for t in tokens)

    def has_tokens(self, kind: Literal["movie", "show"], tokens: Iterable[str]) -> bool:
        """Whether any token is held; no tokens at all is never reported missing."""
        tokens = frozenset(tokens)
        held = self._movies if kind == "movie" else self._shows
        return not tokens or not tokens.isdisjoint(held)

    def has_season_tokens(self, tokens: Iterable[str], season: int) -> bool:
        """Whether any show token holds the season; no tokens is never reported missing."""
        tokens = frozenset(tokens)
        return not tokens or any((t, season) in self._seasons for t in tokens)

    def has_episode_tokens(self, tokens: Iterable[str], season: int, episode: int) -> bool:
        """Whether any show token holds the episode; no tokens is never reported missing."""
        tokens = frozenset(tokens)
        return not tokens or any((t, season, episode) in self._episodes for t in tokens)
