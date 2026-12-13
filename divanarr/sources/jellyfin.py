from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

import httpx

from divanarr import __version__
from divanarr.config import Settings
from divanarr.library import LibraryItem
from divanarr.models import ExternalIds, MediaKind, SeasonInfo, SourceAccount, WatchFact
from divanarr.sources.http import make_client

PAGE_SIZE = 2000
IDS_BATCH = 100
ITEM_TYPES: dict[str, MediaKind | Literal["series"]] = {"Movie": "movie", "Series": "series"}
TICKS_PER_MINUTE = 600_000_000
WATCHED_FIELDS = (
    "ProviderIds,SeriesId,UserData,RunTimeTicks,CommunityRating,ProductionYear,"
    "PrimaryImageTag,SeriesPrimaryImageTag,ParentIndexNumber,IndexNumber"
)

_FRACTION_RE = re.compile(r"\.(\d+)")


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Jellyfin emits 7 fractional digits; fromisoformat accepts at most 6.
    text = _FRACTION_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ids(provider_ids: Mapping[str, Any] | None) -> ExternalIds:
    provider_ids = provider_ids or {}
    imdb = provider_ids.get("Imdb")
    return ExternalIds(
        tmdb=_to_int(provider_ids.get("Tmdb")),
        imdb=imdb if isinstance(imdb, str) and imdb else None,
        tvdb=_to_int(provider_ids.get("Tvdb")),
    )


def _series_ids(
    episode: Mapping[str, Any], series: Mapping[str, Mapping[str, Any]]
) -> ExternalIds:
    show = series.get(episode.get("SeriesId") or "", {})
    return _ids(show.get("ProviderIds"))


def _poster(item_id: str | None, tag: str | None) -> str | None:
    if item_id and tag:
        return f"jellyfin:{item_id}:{tag}"
    return None


def jellyfin_auth_header(apikey: str | None) -> str:
    return (
        'MediaBrowser Client="Divanarr", Device="server", DeviceId="divanarr", '
        f'Version="{__version__}", Token="{apikey}"'
    )


class JellyfinSource:
    name = "jellyfin"

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._owns_client = client is None
        if client is None:
            auth = jellyfin_auth_header(settings.jellyfin_apikey)
            client = make_client(
                settings.jellyfin_url or "", {"Authorization": auth}, settings.http_timeout
            )
        self._client = client

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _items(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            resp = await self._client.get(
                path,
                params={
                    **params,
                    "SortBy": "SortName,Id",  # stable order, so pages neither skip nor repeat
                    "StartIndex": str(start),
                    "Limit": str(PAGE_SIZE),
                },
            )
            resp.raise_for_status()
            items = resp.json().get("Items") or []
            out.extend(items)
            if len(items) < PAGE_SIZE:
                return out
            start += PAGE_SIZE

    async def accounts(self) -> list[SourceAccount]:
        resp = await self._client.get("/Users")
        resp.raise_for_status()
        return [
            SourceAccount(
                id=f"jellyfin:{user['Id']}",
                source="jellyfin",
                username=user["Name"],
                server_type="jellyfin",
                direct=True,
            )
            for user in resp.json()
        ]

    async def _series(self, path: str) -> dict[str, dict[str, Any]]:
        items = await self._items(
            path,
            {"IncludeItemTypes": "Series", "Recursive": "true", "Fields": "ProviderIds"},
        )
        return {item["Id"]: item for item in items}

    async def watched(self, account: SourceAccount) -> list[WatchFact]:
        uid = account.id.removeprefix("jellyfin:")
        path = f"/Users/{uid}/Items"
        base = {
            "IncludeItemTypes": "Movie,Episode",
            "Recursive": "true",
            "Fields": WATCHED_FIELDS,
        }
        played = await self._items(path, {**base, "Filters": "IsPlayed"})
        resumable = await self._items(path, {**base, "Filters": "IsResumable"})
        series = await self._series(path)

        facts: list[WatchFact] = []
        seen: set[str] = set()
        for item in played + [i for i in resumable if self._past_threshold(i)]:
            if item["Id"] in seen:
                continue
            fact = self._fact(account, item, series)
            if fact is not None:
                seen.add(item["Id"])
                facts.append(fact)
        return facts

    async def library(self) -> list[LibraryItem]:
        """Every movie and episode on the server, watched or not. Episodes carry show ids."""
        items = await self._items(
            "/Items",
            {
                "IncludeItemTypes": "Movie,Episode",
                "Recursive": "true",
                "Fields": "ProviderIds",
                "IsMissing": "false",
            },
        )
        series = await self._series("/Items")
        out: list[LibraryItem] = []
        for item in items:
            if item.get("Type") == "Episode":
                season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
                if season is None or episode is None:
                    continue
                out.append(LibraryItem("episode", _series_ids(item, series), season, episode))
            else:
                out.append(LibraryItem("movie", _ids(item.get("ProviderIds"))))
        return out

    def _past_threshold(self, item: Mapping[str, Any]) -> bool:
        runtime = item.get("RunTimeTicks") or 0
        position = (item.get("UserData") or {}).get("PlaybackPositionTicks") or 0
        return runtime > 0 and position / runtime >= self._settings.watch_threshold

    @staticmethod
    def _fact(
        account: SourceAccount, item: Mapping[str, Any], series: Mapping[str, Mapping[str, Any]]
    ) -> WatchFact | None:
        user_data = item.get("UserData") or {}
        runtime = item.get("RunTimeTicks")
        common = dict(
            account_id=account.id,
            watched_at=_parse_date(user_data.get("LastPlayedDate")),
            play_count=max(1, user_data.get("PlayCount") or 0),
            runtime_minutes=runtime // TICKS_PER_MINUTE if runtime else None,
            rating=item.get("CommunityRating"),
            title=item.get("Name") or "",
        )
        if item.get("Type") == "Episode":
            season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
            if season is None or episode is None:
                return None
            show = series.get(item.get("SeriesId") or "", {})
            return WatchFact(
                **common,
                kind="episode",
                year=item.get("ProductionYear"),
                ids=_series_ids(item, series),
                season=season,
                episode=episode,
                poster=_poster(item.get("SeriesId"), item.get("SeriesPrimaryImageTag")),
                show_title=item.get("SeriesName") or show.get("Name"),
            )
        return WatchFact(
            **common,
            kind="movie",
            year=item.get("ProductionYear"),
            ids=_ids(item.get("ProviderIds")),
            season=None,
            episode=None,
            poster=_poster(item["Id"], (item.get("ImageTags") or {}).get("Primary")),
            show_title=None,
        )

    async def items_by_id(
        self, ids: list[str]
    ) -> dict[str, tuple[MediaKind | Literal["series"], ExternalIds, str]]:
        """Movies and series by Jellyfin item id: (type, provider ids, name).

        Ids that are missing, or are neither a movie nor a series, are left out.
        """
        out: dict[str, tuple[MediaKind | Literal["series"], ExternalIds, str]] = {}
        unique = list(dict.fromkeys(ids))
        for start in range(0, len(unique), IDS_BATCH):
            batch = unique[start : start + IDS_BATCH]
            items = await self._items(
                "/Items",
                {"Ids": ",".join(batch), "Recursive": "true", "Fields": "ProviderIds"},
            )
            for item in items:
                kind = ITEM_TYPES.get(item.get("Type") or "")
                if kind is not None:
                    out[item["Id"]] = (kind, _ids(item.get("ProviderIds")), item.get("Name") or "")
        return out

    async def seasons(self) -> list[SeasonInfo]:
        series = await self._series("/Items")
        episodes = await self._items(
            "/Items",
            {
                "IncludeItemTypes": "Episode",
                "Recursive": "true",
                "Fields": "SeriesId,ParentIndexNumber,IndexNumber",
            },
        )
        numbers: dict[tuple[str, int], set[int]] = {}
        for ep in episodes:
            series_id, season, number = (
                ep.get("SeriesId"),
                ep.get("ParentIndexNumber"),
                ep.get("IndexNumber"),
            )
            if not series_id or not season or number is None:
                continue
            numbers.setdefault((series_id, season), set()).add(number)

        out: list[SeasonInfo] = []
        for (series_id, season), nums in sorted(numbers.items()):
            show = series.get(series_id)
            if show is None:
                continue
            ids = _ids(show.get("ProviderIds"))
            if ids.is_empty():
                continue
            out.append(
                SeasonInfo(
                    show_ids=ids,
                    show_title=show.get("Name") or "",
                    season=season,
                    episode_count=len(nums),
                    source="jellyfin",
                    poster=_poster(series_id, (show.get("ImageTags") or {}).get("Primary")),
                )
            )
        return out
