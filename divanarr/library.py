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
            if item.kind == "movie":
                index._movies |= item.ids.tokens("movie")
                continue
            tokens = item.ids.tokens("show")
            index._shows |= tokens
            # Episodes without a season or episode number skip the season and episode sets.
            for token in tokens:
                if item.season is not None:
                    index._seasons.add((token, item.season))
                    if item.episode is not None:
                        index._episodes.add((token, item.season, item.episode))
        return index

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
