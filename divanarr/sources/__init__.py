from __future__ import annotations

from typing import Literal, Protocol

from divanarr.config import Settings
from divanarr.models import SeasonInfo, SourceAccount, WatchFact


class Source(Protocol):
    name: Literal["jellyfin", "plex", "tracearr"]

    async def accounts(self) -> list[SourceAccount]: ...

    async def watched(self, account: SourceAccount) -> list[WatchFact]: ...

    async def seasons(self) -> list[SeasonInfo]: ...

    async def aclose(self) -> None: ...


def build_sources(settings: Settings) -> list[Source]:
    """Return the adapters for the sources that are configured."""
    sources: list[Source] = []
    if settings.has_jellyfin:
        from divanarr.sources.jellyfin import JellyfinSource

        sources.append(JellyfinSource(settings))
    if settings.has_plex:
        from divanarr.sources.plex import PlexSource

        sources.append(PlexSource(settings))
    if settings.has_tracearr:
        from divanarr.sources.tracearr import TracearrSource

        sources.append(TracearrSource(settings))
    return sources
