import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    tracearr_url: str | None
    tracearr_apikey: str | None
    jellyfin_url: str | None
    jellyfin_apikey: str | None
    plex_url: str | None
    plex_token: str | None
    refresh_minutes: int
    watch_threshold: float
    http_timeout: float
    poster_max_height: int
    poster_cache_ttl_hours: int
    port: int
    trakt_client_id: str | None = None
    trakt_client_secret: str | None = None
    trakt_api_url: str = "https://api.trakt.tv"
    mirror_window_hours: int = 24
    trakt_events: bool = True
    allowed_hosts: tuple[str, ...] = ()

    @property
    def has_tracearr(self) -> bool:
        return bool(self.tracearr_url and self.tracearr_apikey)

    @property
    def has_jellyfin(self) -> bool:
        return bool(self.jellyfin_url and self.jellyfin_apikey)

    @property
    def has_trakt(self) -> bool:
        return bool(self.trakt_client_id and self.trakt_client_secret)

    @property
    def has_plex(self) -> bool:
        return bool(self.plex_url and self.plex_token)


def _url(value: str | None) -> str | None:
    if not value:
        return None
    return value.rstrip("/") or None


def _hosts(value: str | None) -> tuple[str, ...]:
    hosts = tuple(h.strip().lower() for h in (value or "").split(",") if h.strip())
    for host in hosts:
        if ":" in host or "/" in host:
            raise ValueError(f"ALLOWED_HOSTS takes bare host names, without scheme or port: {host}")
    return hosts


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    settings = Settings(
        data_dir=Path(env.get("DATA_DIR", "/data")),
        tracearr_url=_url(env.get("TRACEARR_URL")),
        tracearr_apikey=env.get("TRACEARR_APIKEY") or None,
        jellyfin_url=_url(env.get("JELLYFIN_URL")),
        jellyfin_apikey=env.get("JELLYFIN_APIKEY") or None,
        plex_url=_url(env.get("PLEX_URL")),
        plex_token=env.get("PLEX_TOKEN") or None,
        refresh_minutes=int(env.get("REFRESH_MINUTES", "30")),
        watch_threshold=float(env.get("WATCH_THRESHOLD", "0.95")),
        http_timeout=float(env.get("HTTP_TIMEOUT", "10")),
        poster_max_height=int(env.get("POSTER_MAX_HEIGHT", "500")),
        poster_cache_ttl_hours=int(env.get("POSTER_CACHE_TTL_HOURS", "72")),
        port=int(env.get("PORT", "8090")),
        trakt_client_id=env.get("TRAKT_CLIENT_ID") or None,
        trakt_client_secret=env.get("TRAKT_CLIENT_SECRET") or None,
        trakt_api_url=_url(env.get("TRAKT_API_URL")) or "https://api.trakt.tv",
        mirror_window_hours=int(env.get("MIRROR_WINDOW_HOURS", "24")),
        trakt_events=env.get("TRAKT_EVENTS", "true").strip().lower()
        not in ("0", "false", "no", "off"),
        allowed_hosts=_hosts(env.get("ALLOWED_HOSTS")),
    )
    if not (settings.has_tracearr or settings.has_jellyfin or settings.has_plex):
        raise ValueError("No media source configured: set Tracearr, Jellyfin or Plex URL and key")
    if not 0 < settings.watch_threshold <= 1:
        raise ValueError("WATCH_THRESHOLD must be in (0, 1]")
    if settings.refresh_minutes < 1:
        raise ValueError("REFRESH_MINUTES must be >= 1")
    if settings.mirror_window_hours < 0:
        raise ValueError("MIRROR_WINDOW_HOURS must be >= 0")
    return settings
