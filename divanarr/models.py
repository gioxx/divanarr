from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

MediaKind = Literal["movie", "episode"]

_IMDB_RE = re.compile(r"^tt\d+$")


def _valid_positive_int(value: int | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _valid_imdb(value: str | None) -> str | None:
    if isinstance(value, str) and _IMDB_RE.match(value.lower()):
        return value
    return None


@dataclass(frozen=True)
class ExternalIds:
    tmdb: int | None = None
    imdb: str | None = None
    tvdb: int | None = None

    def tokens(self, namespace: Literal["movie", "show"]) -> frozenset[str]:
        out: set[str] = set()
        tmdb = _valid_positive_int(self.tmdb)
        if tmdb is not None:
            out.add(f"{namespace}|tmdb:{tmdb}")
        imdb = _valid_imdb(self.imdb)
        if imdb is not None:
            out.add(f"{namespace}|imdb:{imdb.lower()}")
        tvdb = _valid_positive_int(self.tvdb)
        if tvdb is not None:
            out.add(f"{namespace}|tvdb:{tvdb}")
        return frozenset(out)

    def is_empty(self) -> bool:
        return (
            _valid_positive_int(self.tmdb) is None
            and _valid_imdb(self.imdb) is None
            and _valid_positive_int(self.tvdb) is None
        )

    def to_json(self) -> str:
        return json.dumps({"tmdb": self.tmdb, "imdb": self.imdb, "tvdb": self.tvdb})

    @classmethod
    def from_json(cls, s: str) -> ExternalIds:
        data = json.loads(s)
        return cls(tmdb=data.get("tmdb"), imdb=data.get("imdb"), tvdb=data.get("tvdb"))


@dataclass(frozen=True)
class SourceAccount:
    id: str
    source: Literal["jellyfin", "plex", "tracearr"]
    username: str
    server_type: Literal["jellyfin", "plex"]
    direct: bool


@dataclass(frozen=True)
class WatchFact:
    account_id: str
    kind: MediaKind
    title: str
    year: int | None
    ids: ExternalIds
    season: int | None
    episode: int | None
    watched_at: datetime | None
    play_count: int
    runtime_minutes: int | None
    rating: float | None
    poster: str | None
    show_title: str | None


@dataclass(frozen=True)
class SeasonInfo:
    show_ids: ExternalIds
    show_title: str
    season: int
    episode_count: int
    source: Literal["jellyfin", "plex", "tracearr"]
    poster: str | None


@dataclass(frozen=True)
class Play:
    play_id: str
    tracearr_user_id: str
    kind: MediaKind
    title: str
    show_title: str | None
    year: int | None
    ids: ExternalIds
    show_media_id: str | None
    season: int | None
    episode: int | None
    started_at: datetime
    stopped_at: datetime | None
    watched: bool
