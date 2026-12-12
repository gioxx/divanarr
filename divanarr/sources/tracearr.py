from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from divanarr.config import Settings
from divanarr.models import ExternalIds, Play, SeasonInfo, SourceAccount, WatchFact
from divanarr.posters import tracearr_poster_ref
from divanarr.sources.http import make_client

logger = logging.getLogger("divanarr.sources.tracearr")

USERS_PAGE_SIZE = 100
WATCHED_PAGE_SIZE = 500
HISTORY_PAGE_SIZE = 100
LOW_REMAINING = 5
MAX_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = 10
MAX_SLEEP_SECONDS = 120
MAX_PAGES = 1000
ACCOUNT_PREFIX = "tracearr:"


def _int_header(headers: Mapping[str, str], name: str) -> int | None:
    try:
        return int(headers[name])
    except (KeyError, ValueError):
        return None


def _ids(imdb: Any, tmdb: Any, tvdb: Any) -> ExternalIds:
    return ExternalIds(tmdb=tmdb, imdb=imdb, tvdb=tvdb)


def _watched_at(day: str | None) -> datetime | None:
    if not day:
        return None
    try:
        return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None


class TracearrSource:
    name = "tracearr"

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._owns_client = client is None
        if client is None:
            client = make_client(
                f"{settings.tracearr_url}/api/v2/public",
                {"Authorization": f"Bearer {settings.tracearr_apikey}"},
                settings.http_timeout,
            )
        self._client = client

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        retries = 0
        while True:
            resp = await self._client.get(path, params=params)
            if resp.status_code == 429 and retries < MAX_RETRIES:
                retries += 1
                wait = _int_header(resp.headers, "retry-after")
                if wait is None:
                    wait = _int_header(resp.headers, "x-ratelimit-reset")
                wait = DEFAULT_BACKOFF_SECONDS if wait is None else wait
                await self._sleep(min(wait, MAX_SLEEP_SECONDS))
                continue
            resp.raise_for_status()
            remaining = _int_header(resp.headers, "x-ratelimit-remaining")
            reset = _int_header(resp.headers, "x-ratelimit-reset")
            if remaining is not None and remaining < LOW_REMAINING and reset is not None:
                await self._sleep(min(reset + 1, MAX_SLEEP_SECONDS))
            return resp.json()

    async def _paged(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor
            body = await self._get(path, page_params)
            out.extend(body.get("data") or [])
            cursor = (body.get("meta") or {}).get("nextCursor")
            if not cursor:
                return out
            if cursor in seen:
                logger.warning("%s returned a repeated cursor; stopping paging", path)
                return out
            seen.add(cursor)
        logger.warning("%s still had more after %d pages; stopping paging", path, MAX_PAGES)
        return out

    async def accounts(self) -> list[SourceAccount]:
        users = await self._paged("/users", {"pageSize": str(USERS_PAGE_SIZE)})
        out: list[SourceAccount] = []
        for user in users:
            active = [a for a in user.get("accounts") or [] if not a.get("removed_at")]
            if not active:
                continue
            out.append(
                SourceAccount(
                    id=f"{ACCOUNT_PREFIX}{user['id']}",
                    source="tracearr",
                    username=user["username"],
                    server_type=active[0]["server_type"],
                    direct=False,
                )
            )
        return out

    @staticmethod
    def _user_id(account: SourceAccount) -> str:
        if account.source != "tracearr" or not account.id.startswith(ACCOUNT_PREFIX):
            raise ValueError(f"unknown Tracearr account {account.id}")
        return account.id[len(ACCOUNT_PREFIX) :]

    async def _watched_rows(
        self, user_id: str, media_type: str, min_state: str
    ) -> list[dict[str, Any]]:
        return await self._paged(
            "/watched-media",
            {
                "media_type": media_type,
                "user_id": user_id,
                "min_state": min_state,
                "pageSize": str(WATCHED_PAGE_SIZE),
            },
        )

    async def watched(self, account: SourceAccount) -> list[WatchFact]:
        user_id = self._user_id(account)
        facts: list[WatchFact] = []
        for row in await self._watched_rows(user_id, "movie", "watched"):
            facts.append(
                self._fact(
                    account,
                    row,
                    kind="movie",
                    ids=_ids(row.get("imdb_id"), row.get("tmdb_id"), row.get("tvdb_id")),
                )
            )
        for row in await self._watched_rows(user_id, "episode", "watched"):
            if row.get("season_number") is None or row.get("episode_number") is None:
                continue
            facts.append(
                self._fact(
                    account,
                    row,
                    kind="episode",
                    ids=_ids(
                        row.get("show_imdb_id"), row.get("show_tmdb_id"), row.get("show_tvdb_id")
                    ),
                )
            )
        return facts

    @staticmethod
    def _fact(
        account: SourceAccount, row: Mapping[str, Any], *, kind: str, ids: ExternalIds
    ) -> WatchFact:
        is_episode = kind == "episode"
        return WatchFact(
            account_id=account.id,
            kind="episode" if is_episode else "movie",
            title=row.get("title") or "",
            year=row.get("year"),
            ids=ids,
            season=row.get("season_number") if is_episode else None,
            episode=row.get("episode_number") if is_episode else None,
            watched_at=_watched_at(row.get("last_watched_day")),
            play_count=max(1, row.get("plays") or 0),
            runtime_minutes=None,
            rating=None,
            poster=tracearr_poster_ref(row.get("poster_url")),
            show_title=row.get("show_title") if is_episode else None,
        )

    async def plays(
        self, since: datetime | None, show_ids: Mapping[str, ExternalIds]
    ) -> list[Play]:
        out: list[Play] = []
        for media_type in ("movie", "episode"):
            params = {
                "watched": "true",
                "media_type": media_type,
                "pageSize": str(HISTORY_PAGE_SIZE),
            }
            if since is not None:
                params["since"] = since.astimezone(UTC).isoformat()
            for row in await self._paged("/history", params):
                try:
                    out.append(self._play(row, media_type, show_ids))
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    # The type only: a row's values may be anything.
                    logger.warning(
                        "skipping a malformed Tracearr history row: %s", type(exc).__name__
                    )
        return out

    @staticmethod
    def _play(
        row: Mapping[str, Any], media_type: str, show_ids: Mapping[str, ExternalIds]
    ) -> Play:
        is_episode = media_type == "episode"
        show_media_id = row.get("show_media_id")
        show_media_id = str(show_media_id) if show_media_id else None
        if is_episode:
            ids = show_ids.get(show_media_id, ExternalIds()) if show_media_id else ExternalIds()
        else:
            ids = _ids(row.get("imdb_id"), row.get("tmdb_id"), row.get("tvdb_id"))
        stopped = row.get("stopped_at")
        return Play(
            play_id=str(row["id"]),
            tracearr_user_id=str(row["user"]["id"]),
            kind="episode" if is_episode else "movie",
            title=row.get("media_title") or "",
            show_title=row.get("show_title") if is_episode else None,
            year=row.get("year"),
            ids=ids,
            show_media_id=show_media_id if is_episode else None,
            season=row.get("season_number") if is_episode else None,
            episode=row.get("episode_number") if is_episode else None,
            started_at=datetime.fromisoformat(row["started_at"]),
            stopped_at=datetime.fromisoformat(stopped) if stopped else None,
            watched=bool(row.get("watched")),
        )

    async def seasons(self) -> list[SeasonInfo]:
        return []

    async def watched_shows(
        self, account: SourceAccount
    ) -> list[tuple[str, ExternalIds, str]]:
        rows = await self._watched_rows(self._user_id(account), "show", "partial")
        return [
            (
                str(row["media_id"]),
                _ids(row.get("imdb_id"), row.get("tmdb_id"), row.get("tvdb_id")),
                row.get("title") or "",
            )
            for row in rows
        ]

    async def show_seasons(
        self, show_media_id: str, show_ids: ExternalIds, show_title: str
    ) -> list[SeasonInfo]:
        body = await self._get(f"/media/{show_media_id}/children")
        return [
            SeasonInfo(
                show_ids=show_ids,
                show_title=show_title,
                season=row["season_number"],
                episode_count=row.get("episode_count") or 0,
                source="tracearr",
                poster=None,
            )
            for row in body.get("data") or []
            if row.get("season_number")
        ]
