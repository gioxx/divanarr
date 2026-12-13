"""Quick links to the user's other self-hosted services: validation and ordering."""

from __future__ import annotations

import builtins
import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from divanarr.db import Repo

MAX_LINKS = 30
MAX_NAME_LENGTH = 40
MAX_URL_LENGTH = 2048
SCHEMES = frozenset({"http", "https"})

# Bundled logos, in the order the Settings picker shows them. "link" is the app's own
# generic icon (from _icons.html); every other key has static/img/apps/<key>.svg.
ICONS: tuple[str, ...] = (
    "link",
    "prowlarr",
    "sonarr",
    "radarr",
    "lidarr",
    "readarr",
    "bazarr",
    "tracearr",
    "transmission",
    "qbittorrent",
    "sabnzbd",
    "nzbget",
    "plex",
    "jellyfin",
    "emby",
    "overseerr",
    "jellyseerr",
    "tautulli",
    "portainer",
    "komodo",
    "home-assistant",
    "proxmox",
    "unraid",
    "nextcloud",
    "pi-hole",
    "adguard-home",
    "uptime-kuma",
    "grafana",
)

# Product names as their projects write them; "link" is translated in the templates.
ICON_LABELS: dict[str, str] = {
    "prowlarr": "Prowlarr",
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "lidarr": "Lidarr",
    "readarr": "Readarr",
    "bazarr": "Bazarr",
    "tracearr": "Tracearr",
    "transmission": "Transmission",
    "qbittorrent": "qBittorrent",
    "sabnzbd": "SABnzbd",
    "nzbget": "NZBGet",
    "plex": "Plex",
    "jellyfin": "Jellyfin",
    "emby": "Emby",
    "overseerr": "Overseerr",
    "jellyseerr": "Jellyseerr",
    "tautulli": "Tautulli",
    "portainer": "Portainer",
    "komodo": "Komodo",
    "home-assistant": "Home Assistant",
    "proxmox": "Proxmox",
    "unraid": "Unraid",
    "nextcloud": "Nextcloud",
    "pi-hole": "Pi-hole",
    "adguard-home": "AdGuard Home",
    "uptime-kuma": "Uptime Kuma",
    "grafana": "Grafana",
}


@dataclass(frozen=True)
class Link:
    id: int
    name: str
    url: str
    icon: str
    position: int


class LinkError(ValueError):
    """Input the service refuses; `key` is the i18n key of the message to show."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def clean_name(name: str) -> str:
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= MAX_NAME_LENGTH:
        raise LinkError("settings.links.error.name")
    return cleaned


def clean_url(url: str) -> str:
    """An absolute http(s) URL with a host; anything else (javascript:, data:, //x) is refused."""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_URL_LENGTH:
        raise LinkError("settings.links.error.url")
    # No whitespace of any kind (tab, NBSP...) and no control or format characters inside.
    if any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in cleaned):
        raise LinkError("settings.links.error.url")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port  # raises ValueError for a port that is not a number in range
    except ValueError:
        raise LinkError("settings.links.error.url") from None
    # urlsplit lowercases the scheme; "//host" has none and "https:x" has no host.
    if parts.scheme not in SCHEMES or not parts.hostname:
        raise LinkError("settings.links.error.url")
    return cleaned


def clean_icon(icon: str) -> str:
    return icon if icon in ICONS else "link"


class LinksService:
    def __init__(self, repo: Repo) -> None:
        self.rebind(repo)

    def rebind(self, repo: Repo) -> None:
        """Point at a new repo (after the database file was replaced)."""
        self._repo = repo

    def list(self) -> builtins.list[Link]:
        """Links in display order. A row whose URL is not a valid http(s) URL (a hand-edited
        database) is left out, and an unknown icon shows as the generic one."""
        with self._repo.lock:
            rows = self._repo.conn.execute(
                "SELECT id, name, url, icon, position FROM links ORDER BY position, id"
            ).fetchall()
        links = []
        for r in rows:
            try:
                url = clean_url(r[2]) if isinstance(r[2], str) else None
            except LinkError:
                url = None
            if url is None:
                continue
            icon = clean_icon(r[3]) if isinstance(r[3], str) else "link"
            links.append(Link(r[0], str(r[1]), url, icon, r[4]))
        return links

    def check_stored(self) -> None:
        """Raise LinkError unless every stored row would pass add() (used on restore)."""
        with self._repo.lock:
            rows = self._repo.conn.execute("SELECT name, url, icon FROM links").fetchall()
        if len(rows) > MAX_LINKS:
            raise LinkError("settings.links.error.limit")
        for name, url, icon in rows:
            if not (isinstance(name, str) and isinstance(url, str) and isinstance(icon, str)):
                raise LinkError("settings.links.error.url")
            if clean_name(name) != name or clean_url(url) != url:
                raise LinkError("settings.links.error.url")

    def _get(self, link_id: int) -> Link:
        row = self._repo.conn.execute(
            "SELECT id, name, url, icon, position FROM links WHERE id = ?", (link_id,)
        ).fetchone()
        if row is None:
            raise LookupError(link_id)
        return Link(row[0], row[1], row[2], row[3], row[4])

    def add(self, name: str, url: str, icon: str) -> Link:
        name, url, icon = clean_name(name), clean_url(url), clean_icon(icon)
        with self._repo.transaction():
            conn = self._repo.conn
            count = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
            if count >= MAX_LINKS:
                raise LinkError("settings.links.error.limit")
            position = conn.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM links"
            ).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO links (name, url, icon, position) VALUES (?, ?, ?, ?)",
                (name, url, icon, position),
            )
            assert cur.lastrowid is not None
            return Link(cur.lastrowid, name, url, icon, position)

    def update(self, link_id: int, name: str, url: str, icon: str) -> Link:
        with self._repo.transaction():
            current = self._get(link_id)
            name, url, icon = clean_name(name), clean_url(url), clean_icon(icon)
            self._repo.conn.execute(
                "UPDATE links SET name = ?, url = ?, icon = ? WHERE id = ?",
                (name, url, icon, link_id),
            )
            return Link(link_id, name, url, icon, current.position)

    def move(self, link_id: int, direction: Literal["up", "down"]) -> None:
        """Swap with the neighbour above or below; at either end nothing changes."""
        with self._repo.transaction():
            self._get(link_id)
            ordered = self._ordered_ids()
            index = ordered.index(link_id)
            other = index - 1 if direction == "up" else index + 1
            if not 0 <= other < len(ordered):
                return
            ordered[index], ordered[other] = ordered[other], ordered[index]
            self._renumber(ordered)

    def delete(self, link_id: int) -> None:
        with self._repo.transaction():
            self._get(link_id)
            self._repo.conn.execute("DELETE FROM links WHERE id = ?", (link_id,))
            self._renumber(self._ordered_ids())

    def _ordered_ids(self) -> builtins.list[int]:
        rows = self._repo.conn.execute("SELECT id FROM links ORDER BY position, id").fetchall()
        return [r[0] for r in rows]

    def _renumber(self, ordered: builtins.list[int]) -> None:
        self._repo.conn.executemany(
            "UPDATE links SET position = ? WHERE id = ?",
            [(position, link_id) for position, link_id in enumerate(ordered)],
        )
