from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from divanarr.config import Settings
from divanarr.library import LibraryItem
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact
from divanarr.sources.http import make_client

PAGE_SIZE = 1000
MS_PER_MINUTE = 60_000
ADMIN_ACCOUNT_ID = 1
FALLBACK_USERNAME = "plex-admin"


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_LEGACY_AGENTS = {
    "com.plexapp.agents.imdb": "imdb",
    "com.plexapp.agents.themoviedb": "tmdb",
    "com.plexapp.agents.thetvdb": "tvdb",
}


def _legacy_guid(guid: Any) -> list[str]:
    """Turn a legacy agent guid into a `scheme://id` entry; tvdb keeps the show id only."""
    agent, _, rest = str(guid or "").partition("://")
    scheme = _LEGACY_AGENTS.get(agent)
    value = rest.split("?", 1)[0].split("/", 1)[0]
    return [f"{scheme}://{value}"] if scheme and value else []


def _ids(item: Mapping[str, Any]) -> ExternalIds:
    """Ids from the `Guid` array, or from the legacy agent `guid` when the array is absent."""
    guids = [str(g.get("id") or "") for g in item.get("Guid") or []]
    if not guids:
        guids = _legacy_guid(item.get("guid"))
    tmdb: int | None = None
    imdb: str | None = None
    tvdb: int | None = None
    for guid in guids:
        scheme, _, value = guid.partition("://")
        if scheme == "imdb" and value:
            imdb = value
        elif scheme == "tmdb":
            tmdb = _to_int(value)
        elif scheme == "tvdb":
            tvdb = _to_int(value)
    return ExternalIds(tmdb=tmdb, imdb=imdb, tvdb=tvdb)


def _show_ids(
    episode: Mapping[str, Any], shows: Mapping[str, Mapping[str, Any]]
) -> ExternalIds:
    show = shows.get(str(episode.get("grandparentRatingKey")), {})
    return _ids(show)


def _poster(thumb: str | None) -> str | None:
    return f"plex:{thumb}" if thumb else None


def _watched_at(value: Any) -> datetime | None:
    seconds = _to_int(value)
    return datetime.fromtimestamp(seconds, tz=UTC) if seconds else None


class PlexSource:
    name = "plex"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._owns_client = client is None
        if client is None:
            client = make_client(
                settings.plex_url or "",
                {"X-Plex-Token": settings.plex_token or "", "Accept": "application/json"},
                settings.http_timeout,
            )
        self._client = client
        self._machine_id: str | None = None
        self._scan: tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def reset_cache(self) -> None:
        self._scan = None

    async def _container(self, path: str) -> dict[str, Any]:
        resp = await self._client.get(path)
        resp.raise_for_status()
        return resp.json().get("MediaContainer") or {}

    async def _items(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            resp = await self._client.get(
                path,
                params=params,
                headers={
                    "X-Plex-Container-Start": str(start),
                    "X-Plex-Container-Size": str(PAGE_SIZE),
                },
            )
            resp.raise_for_status()
            items = (resp.json().get("MediaContainer") or {}).get("Metadata") or []
            out.extend(items)
            if len(items) < PAGE_SIZE:
                return out
            start += PAGE_SIZE

    async def _machine_identifier(self) -> str:
        if self._machine_id is None:
            container = await self._container("/identity")
            self._machine_id = str(container["machineIdentifier"])
        return self._machine_id

    async def accounts(self) -> list[SourceAccount]:
        machine_id = await self._machine_identifier()
        container = await self._container("/accounts")
        username = FALLBACK_USERNAME
        for account in container.get("Account") or []:
            if account.get("id") == ADMIN_ACCOUNT_ID and account.get("name"):
                username = account["name"]
                break
        return [
            SourceAccount(
                id=f"plex:{machine_id}:admin",
                source="plex",
                username=username,
                server_type="plex",
                direct=True,
            )
        ]

    async def _sections(self, kind: str) -> list[str]:
        container = await self._container("/library/sections")
        return [d["key"] for d in container.get("Directory") or [] if d.get("type") == kind]

    async def _all(self, key: str, type_id: int) -> list[dict[str, Any]]:
        return await self._items(
            f"/library/sections/{key}/all", {"type": str(type_id), "includeGuids": "1"}
        )

    async def _episode_scan(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        if self._scan is None:
            shows: dict[str, dict[str, Any]] = {}
            episodes: list[dict[str, Any]] = []
            for key in await self._sections("show"):
                for show in await self._all(key, 2):
                    shows[str(show["ratingKey"])] = show
                episodes.extend(await self._all(key, 4))
            self._scan = (shows, episodes)
        return self._scan

    def _is_watched(self, item: Mapping[str, Any]) -> bool:
        if (item.get("viewCount") or 0) >= 1:
            return True
        duration = item.get("duration") or 0
        offset = item.get("viewOffset") or 0
        return duration > 0 and offset / duration >= self._settings.watch_threshold

    async def watched(self, account: SourceAccount) -> list[WatchFact]:
        if account.id != f"plex:{await self._machine_identifier()}:admin":
            raise ValueError(f"unknown Plex account {account.id}")
        facts: list[WatchFact] = []
        for key in await self._sections("movie"):
            for item in await self._all(key, 1):
                if self._is_watched(item):
                    facts.append(self._fact(account, item, None))
        shows, episodes = await self._episode_scan()
        for item in episodes:
            if not self._is_watched(item):
                continue
            fact = self._fact(account, item, shows)
            if fact is not None:
                facts.append(fact)
        return facts

    async def library(self) -> list[LibraryItem]:
        """Every movie and episode on the server, watched or not. Episodes carry show ids."""
        out: list[LibraryItem] = []
        for key in await self._sections("movie"):
            for item in await self._all(key, 1):
                out.append(LibraryItem("movie", _ids(item)))
        shows, episodes = await self._episode_scan()
        for item in episodes:
            season, episode = item.get("parentIndex"), item.get("index")
            if season is None or episode is None:
                continue
            out.append(LibraryItem("episode", _show_ids(item, shows), season, episode))
        return out

    @staticmethod
    def _fact(
        account: SourceAccount,
        item: Mapping[str, Any],
        shows: Mapping[str, Mapping[str, Any]] | None,
    ) -> WatchFact | None:
        duration = item.get("duration")
        common = dict(
            account_id=account.id,
            watched_at=_watched_at(item.get("lastViewedAt")),
            play_count=max(1, item.get("viewCount") or 0),
            runtime_minutes=duration // MS_PER_MINUTE if duration else None,
            rating=item.get("audienceRating") or item.get("rating"),
            title=item.get("title") or "",
            year=item.get("year"),
        )
        if shows is None:
            return WatchFact(
                **common,
                kind="movie",
                ids=_ids(item),
                season=None,
                episode=None,
                poster=_poster(item.get("thumb")),
                show_title=None,
            )
        season, episode = item.get("parentIndex"), item.get("index")
        if season is None or episode is None:
            return None
        show = shows.get(str(item.get("grandparentRatingKey")), {})
        return WatchFact(
            **common,
            kind="episode",
            ids=_show_ids(item, shows),
            season=season,
            episode=episode,
            poster=_poster(item.get("grandparentThumb")),
            show_title=item.get("grandparentTitle") or show.get("title"),
        )

    async def seasons(self) -> list[SeasonInfo]:
        shows, episodes = await self._episode_scan()
        numbers: dict[tuple[str, int], set[int]] = {}
        for ep in episodes:
            show_key = ep.get("grandparentRatingKey")
            season, number = ep.get("parentIndex"), ep.get("index")
            if not show_key or not season or number is None:
                continue
            numbers.setdefault((str(show_key), season), set()).add(number)

        out: list[SeasonInfo] = []
        for (show_key, season), nums in sorted(numbers.items()):
            show = shows.get(show_key)
            if show is None:
                continue
            ids = _ids(show)
            if ids.is_empty():
                continue
            out.append(
                SeasonInfo(
                    show_ids=ids,
                    show_title=show.get("title") or "",
                    season=season,
                    episode_count=len(nums),
                    source="plex",
                    poster=_poster(show.get("thumb")),
                )
            )
        return out
