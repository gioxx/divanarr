"""Poster proxy: validated upstream requests (SSRF boundary) plus a disk cache."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from divanarr.config import Settings
from divanarr.sources.jellyfin import jellyfin_auth_header

PLACEHOLDER_TYPE = "image/svg+xml"
_PLACEHOLDER_PATH = Path(__file__).parent / "web" / "static" / "img" / "placeholder.svg"

RASTER_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
)
MAX_BODY_BYTES = 10 * 1024 * 1024

_JELLYFIN_RE = re.compile(r"jellyfin:([0-9a-f]{32}):([A-Za-z0-9]+)")
_PLEX_RE = re.compile(r"plex:(/library/metadata/[0-9]+/(?:thumb|art)/[0-9]+)")
_TRACEARR_RE = re.compile(r"tracearr:(/api/v1/images/proxy\?[A-Za-z0-9._~%&=+,-]*)")
_TRACEARR_FORBIDDEN = ("..", "\\", "#", "@")
_TRACEARR_PROXY_PATH = "/api/v1/images/proxy"
# Query parameters of Tracearr's image proxy and the shape each value must have.
_TRACEARR_PARAMS = {
    "url": re.compile(r"/[A-Za-z0-9._~/-]*"),  # image path on the media server
    "server": re.compile(r"[A-Za-z0-9-]+"),
    "width": re.compile(r"[0-9]{1,4}"),
    "height": re.compile(r"[0-9]{1,4}"),
}


@lru_cache(maxsize=1)
def _placeholder() -> bytes:
    return _PLACEHOLDER_PATH.read_bytes()


def _valid_tracearr_path(path: str) -> bool:
    """True for `/api/v1/images/proxy?...` with only known, well-formed parameters."""
    if any(bad in path for bad in _TRACEARR_FORBIDDEN):
        return False
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.path != _TRACEARR_PROXY_PATH or parts.fragment:
        return False
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    names = [name for name, _ in pairs]
    if "url" not in names or len(set(names)) != len(names):
        return False
    for name, value in pairs:
        shape = _TRACEARR_PARAMS.get(name)
        if shape is None or not shape.fullmatch(value):
            return False
    url = dict(pairs)["url"]
    return not url.startswith("//") and ".." not in url


def tracearr_poster_ref(poster_url: Any) -> str | None:
    """Stored ref for a Tracearr `poster_url`, or None unless it is a valid proxy path."""
    if not isinstance(poster_url, str):
        return None
    ref = f"tracearr:{poster_url}"
    if not _TRACEARR_RE.fullmatch(ref) or not _valid_tracearr_path(poster_url):
        return None
    return ref


def upstream_request(ref: str, settings: Settings) -> tuple[str, dict[str, str]] | None:
    """Map a stored poster ref to an upstream URL and headers, or None if not allowed."""
    height = settings.poster_max_height
    if m := _JELLYFIN_RE.fullmatch(ref):
        if not settings.has_jellyfin:
            return None
        item_id, tag = m.groups()
        url = (
            f"{settings.jellyfin_url}/Items/{item_id}/Images/Primary"
            f"?tag={tag}&maxHeight={height}"
        )
        return url, {"Authorization": jellyfin_auth_header(settings.jellyfin_apikey)}
    if m := _PLEX_RE.fullmatch(ref):
        if not settings.has_plex:
            return None
        width = round(height * 2 / 3)
        url = (
            f"{settings.plex_url}/photo/:/transcode?width={width}&height={height}"
            f"&url={quote(m.group(1), safe='')}"
        )
        return url, {"X-Plex-Token": settings.plex_token or ""}
    if m := _TRACEARR_RE.fullmatch(ref):
        path = m.group(1)
        if not settings.tracearr_url or not _valid_tracearr_path(path):
            return None
        return f"{settings.tracearr_url}{path}", {}
    return None


class PosterCache:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._dir = settings.data_dir / "posters"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=settings.http_timeout)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _path(self, ref: str) -> Path:
        key = hashlib.sha256(f"{ref}\n{self._settings.poster_max_height}".encode()).hexdigest()
        return self._dir / key

    def _read_fresh(self, path: Path) -> tuple[bytes, str] | None:
        try:
            ttl = self._settings.poster_cache_ttl_hours
            if ttl and time.time() - path.stat().st_mtime > ttl * 3600:
                return None
            media_type = path.with_name(path.name + ".type").read_text().strip()
            return path.read_bytes(), media_type
        except OSError:
            return None

    def _write(self, path: Path, content: bytes, media_type: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        sidecar = path.with_name(path.name + ".type")
        # Sidecar first: an image file is only visible once its type is on disk.
        for target, data in ((sidecar, media_type.encode()), (path, content)):
            tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)

    async def get(self, ref: str) -> tuple[bytes, str]:
        request = upstream_request(ref, self._settings)
        if request is None:
            return _placeholder(), PLACEHOLDER_TYPE
        path = self._path(ref)
        cached = self._read_fresh(path)
        if cached is not None:
            return cached
        url, headers = request
        try:
            async with self._client.stream("GET", url, headers=headers) as response:
                media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if response.status_code != 200 or media_type not in RASTER_TYPES:
                    return _placeholder(), PLACEHOLDER_TYPE
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        return _placeholder(), PLACEHOLDER_TYPE
                    chunks.append(chunk)
        except httpx.HTTPError:
            return _placeholder(), PLACEHOLDER_TYPE
        content = b"".join(chunks)
        try:
            await asyncio.to_thread(self._write, path, content, media_type)
        except OSError:
            pass  # serve the image even if the cache is not writable
        return content, media_type

    def _images(self) -> list[Path]:
        if not self._dir.is_dir():
            return []
        return [
            p
            for p in self._dir.iterdir()
            if p.is_file() and p.suffix not in (".type", ".tmp")
        ]

    def status(self) -> dict[str, int]:
        count = size = 0
        for path in self._images():
            try:
                size += path.stat().st_size
            except FileNotFoundError:
                continue  # removed by a concurrent clear()
            count += 1
        return {"files": count, "bytes": size}

    def clear(self) -> int:
        removed = 0
        if not self._dir.is_dir():
            return 0
        for p in self._dir.iterdir():
            if not p.is_file():
                continue
            is_image = p.suffix not in (".type", ".tmp")
            try:
                p.unlink()
            except OSError:
                continue
            removed += is_image
        return removed
