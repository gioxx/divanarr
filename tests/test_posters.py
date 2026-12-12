import dataclasses
import hashlib
import os
import time
from collections.abc import Callable

import httpx
import pytest

from divanarr.config import Settings
from divanarr.posters import PosterCache, upstream_request

JF = "jellyfin:" + "a" * 32 + ":abc123"
PLEX = "plex:/library/metadata/12345/thumb/1700000000"
TRACEARR = (
    "tracearr:/api/v1/images/proxy?server=11111111-2222-3333-4444-555555555555"
    "&url=%2Flibrary%2Fmetadata%2F1%2Fthumb%2F2&width=300&height=450"
)


def test_rejects_foreign_urls_and_traversal(settings: Settings) -> None:
    for ref in (
        "jellyfin:../../etc",
        "plex:http://evil.example/x",
        "tracearr:/api/v2/public/users",
        "foo:bar",
        "jellyfin:" + "a" * 32 + ":abc/../x",
        "jellyfin:" + "A" * 32 + ":abc",
        "jellyfin:" + "a" * 32 + ":abc\n",
        "plex:/library/metadata/1/thumb/2\n",
        "plex:/library/metadata/1/other/2",
        "tracearr:/api/v1/images/proxy?x=1&url=/../admin",
        "tracearr:/api/v1/images/proxy?x=a b",
        "tracearr:/api/v1/images/proxy?x=1#frag",
        "tracearr:/api/v1/images/proxy@evil.example/x",
        "tracearr:/api/v1/images/proxy?x=\\evil",
        "tracearr:/api/v1/images/proxyx?x=1",
    ):
        assert upstream_request(ref, settings) is None, ref


def test_unconfigured_source_returns_none(settings: Settings) -> None:
    assert upstream_request(JF, dataclasses.replace(settings, jellyfin_url=None)) is None
    assert upstream_request(JF, dataclasses.replace(settings, jellyfin_apikey=None)) is None
    assert upstream_request(PLEX, dataclasses.replace(settings, plex_token=None)) is None
    assert upstream_request(TRACEARR, dataclasses.replace(settings, tracearr_url=None)) is None


def test_jellyfin_ref_builds_url_with_max_height(settings: Settings) -> None:
    request = upstream_request(JF, settings)
    assert request is not None
    url, headers = request
    assert url == (
        f"http://jellyfin.example.local/Items/{'a' * 32}/Images/Primary?tag=abc123&maxHeight=500"
    )
    assert headers["Authorization"].startswith("MediaBrowser ")
    assert 'Token="jellyfin-key"' in headers["Authorization"]


def test_plex_ref_encodes_url_param(settings: Settings) -> None:
    request = upstream_request(PLEX, settings)
    assert request is not None
    url, headers = request
    assert url.startswith("http://plex.example.local/photo/:/transcode?")
    assert "height=500" in url
    assert url.endswith("&url=%2Flibrary%2Fmetadata%2F12345%2Fthumb%2F1700000000")
    assert headers == {"X-Plex-Token": "plex-token"}


def test_tracearr_ref_uses_base_url_without_auth(settings: Settings) -> None:
    request = upstream_request(TRACEARR, settings)
    assert request is not None
    url, headers = request
    assert url == "http://tracearr.example.local" + TRACEARR[len("tracearr:") :]
    assert headers == {}


Handler = Callable[[httpx.Request], httpx.Response]


def _cache(settings: Settings, handler: Handler) -> tuple[PosterCache, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return PosterCache(settings, client), calls


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"IMG", headers={"content-type": "image/jpeg"})


async def test_cache_hit_avoids_second_fetch(settings: Settings) -> None:
    cache, calls = _cache(settings, _ok)
    assert await cache.get(JF) == (b"IMG", "image/jpeg")
    assert await cache.get(JF) == (b"IMG", "image/jpeg")
    assert len(calls) == 1
    assert calls[0].headers["Authorization"].startswith("MediaBrowser ")
    key = hashlib.sha256(f"{JF}\n500".encode()).hexdigest()
    assert (settings.data_dir / "posters" / key).is_file()
    assert (settings.data_dir / "posters" / f"{key}.type").read_text() == "image/jpeg"


async def test_invalid_ref_returns_placeholder_without_fetch(settings: Settings) -> None:
    cache, calls = _cache(settings, _ok)
    data, media_type = await cache.get("plex:http://evil.example/x")
    assert media_type == "image/svg+xml"
    assert data.startswith(b"<svg")
    assert calls == []


async def test_upstream_error_returns_placeholder_not_cached(settings: Settings) -> None:
    cache, calls = _cache(settings, lambda r: httpx.Response(404))
    data, media_type = await cache.get(JF)
    assert media_type == "image/svg+xml" and data.startswith(b"<svg")
    assert cache.status() == {"files": 0, "bytes": 0}
    await cache.get(JF)
    assert len(calls) == 2


async def test_non_image_response_is_not_cached(settings: Settings) -> None:
    cache, _ = _cache(
        settings,
        lambda r: httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}),
    )
    assert (await cache.get(JF))[1] == "image/svg+xml"
    assert cache.status()["files"] == 0


async def test_transport_error_returns_placeholder(settings: Settings) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    cache, _ = _cache(settings, boom)
    assert (await cache.get(JF))[1] == "image/svg+xml"


async def test_ttl_expiry_refetches(settings: Settings) -> None:
    cache, calls = _cache(settings, _ok)
    await cache.get(JF)
    old = time.time() - 73 * 3600
    for f in (settings.data_dir / "posters").iterdir():
        os.utime(f, (old, old))
    await cache.get(JF)
    assert len(calls) == 2


async def test_ttl_zero_never_expires(settings: Settings) -> None:
    s = dataclasses.replace(settings, poster_cache_ttl_hours=0)
    cache, calls = _cache(s, _ok)
    await cache.get(JF)
    old = time.time() - 10000 * 3600
    for f in (s.data_dir / "posters").iterdir():
        os.utime(f, (old, old))
    await cache.get(JF)
    assert len(calls) == 1


async def test_max_height_change_refetches(settings: Settings) -> None:
    cache, _ = _cache(settings, _ok)
    await cache.get(JF)
    other, calls = _cache(dataclasses.replace(settings, poster_max_height=300), _ok)
    await other.get(JF)
    assert len(calls) == 1
    assert cache.status()["files"] == 2


async def test_clear_counts_files(settings: Settings) -> None:
    cache, _ = _cache(settings, _ok)
    await cache.get(JF)
    await cache.get(PLEX)
    assert cache.status() == {"files": 2, "bytes": 6}
    assert cache.clear() == 2
    assert list((settings.data_dir / "posters").iterdir()) == []
    assert cache.status() == {"files": 0, "bytes": 0}
    assert cache.clear() == 0


async def test_svg_upstream_is_placeholder_not_cached(settings: Settings) -> None:
    cache, _ = _cache(
        settings,
        lambda r: httpx.Response(
            200, content=b"<svg/>", headers={"content-type": "image/svg+xml"}
        ),
    )
    assert (await cache.get(JF))[1] == "image/svg+xml"
    assert cache.status()["files"] == 0


async def test_content_type_parameters_and_case_accepted(settings: Settings) -> None:
    cache, _ = _cache(
        settings,
        lambda r: httpx.Response(
            200, content=b"IMG", headers={"content-type": "Image/PNG; charset=binary"}
        ),
    )
    assert (await cache.get(JF))[0] == b"IMG"
    assert cache.status()["files"] == 1


async def test_oversized_body_is_placeholder_not_cached(settings: Settings) -> None:
    big = b"x" * (10 * 1024 * 1024 + 1)
    cache, _ = _cache(
        settings, lambda r: httpx.Response(200, content=big, headers={"content-type": "image/jpeg"})
    )
    assert (await cache.get(JF))[1] == "image/svg+xml"
    assert cache.status()["files"] == 0


def test_concurrent_writes_use_distinct_temp_paths(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = PosterCache(settings)
    seen: list[str] = []
    real = os.replace

    def spy(src: object, dst: object) -> None:
        seen.append(str(src))
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy)
    path = cache._path(JF)
    cache._write(path, b"A", "image/png")
    cache._write(path, b"B", "image/png")
    assert len(seen) == 4 and len(set(seen)) == 4


def test_tracearr_ref_allows_only_known_query_parameters(settings: Settings) -> None:
    base = "tracearr:/api/v1/images/proxy?"
    good_url = "url=%2Flibrary%2Fmetadata%2F1%2Fthumb%2F2"
    assert upstream_request(base + good_url, settings) is not None
    assert upstream_request(base + "server=abc-123&" + good_url + "&width=300", settings)
    for query in (
        "",
        "width=300",  # no image url
        good_url + "&extra=1",
        good_url + "&" + good_url,  # repeated parameter
        "url=%2F%2E%2E%2Fadmin",  # encoded traversal
        "url=http%3A%2F%2Fevil.example%2Fx",
        "url=%2F%2Fevil.example%2Fx",
        "url=library%2Fmetadata",  # not a server path
        good_url + "&width=abc",
        good_url + "&server=a%2Fb",
        good_url + "&width",
    ):
        assert upstream_request(base + query, settings) is None, query


def test_tracearr_poster_ref_maps_proxy_paths_only() -> None:
    from divanarr.posters import tracearr_poster_ref

    path = TRACEARR[len("tracearr:") :]
    assert tracearr_poster_ref(path) == TRACEARR
    for value in (
        None,
        "",
        42,
        "http://tracearr.example.local" + path,
        "/api/v2/public/users",
        "/api/v1/images/proxy?url=%2F%2E%2E%2Fx",
    ):
        assert tracearr_poster_ref(value) is None, value


def test_status_ignores_files_removed_concurrently(settings: Settings, monkeypatch) -> None:
    cache = PosterCache(settings)
    folder = settings.data_dir / "posters"
    folder.mkdir()
    (folder / "kept").write_bytes(b"abc")
    gone = folder / "gone"
    monkeypatch.setattr(cache, "_images", lambda: [folder / "kept", gone])
    assert cache.status() == {"files": 1, "bytes": 3}
