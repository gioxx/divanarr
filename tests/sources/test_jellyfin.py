import json
from pathlib import Path

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.models import ExternalIds, SourceAccount
from divanarr.sources import build_sources
from divanarr.sources.jellyfin import JellyfinSource

FIXTURES = Path(__file__).parent.parent / "fixtures" / "jellyfin"
BASE = "http://jellyfin.example.local"
ALICE = SourceAccount(
    id="jellyfin:u-alice", source="jellyfin", username="alice", server_type="jellyfin", direct=True
)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def page(items: list[dict], total: int | None = None) -> httpx.Response:
    return httpx.Response(200, json={"Items": items, "TotalRecordCount": total or len(items)})


def mock_items(router: respx.MockRouter, *, played, resumable, series) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("IncludeItemTypes") == "Series":
            return httpx.Response(200, json=series)
        if params.get("Filters") == "IsPlayed":
            return played(params) if callable(played) else httpx.Response(200, json=played)
        if params.get("Filters") == "IsResumable":
            return httpx.Response(200, json=resumable)
        raise AssertionError(f"unexpected request {request.url}")

    router.get(f"{BASE}/Users/u-alice/Items").mock(side_effect=handler)


async def test_accounts_maps_users(settings: Settings):
    with respx.mock() as router:
        router.get(f"{BASE}/Users").mock(return_value=httpx.Response(200, json=load("users.json")))
        source = JellyfinSource(settings)
        accounts = await source.accounts()
        await source.aclose()
    assert accounts[0] == ALICE
    assert [a.id for a in accounts] == ["jellyfin:u-alice", "jellyfin:u-bob"]


async def test_watched_includes_played_and_threshold_resumable(settings: Settings):
    with respx.mock() as router:
        mock_items(
            router,
            played=load("played.json"),
            resumable=load("resumable.json"),
            series=load("series.json"),
        )
        source = JellyfinSource(settings)
        facts = await source.watched(ALICE)
        await source.aclose()
    titles = {f.title for f in facts}
    assert titles == {"Heat", "No Poster", "Cat's in the Bag..."}
    heat = next(f for f in facts if f.title == "Heat")
    assert heat.kind == "movie"
    assert heat.year == 1995
    assert heat.ids == ExternalIds(tmdb=949, imdb="tt0113277")
    assert heat.play_count == 2
    assert heat.runtime_minutes == 170
    assert heat.rating == 8.3
    assert heat.poster == "jellyfin:m1:tagm1"
    assert heat.watched_at is not None
    assert (heat.watched_at.year, heat.watched_at.month, heat.watched_at.day) == (2026, 5, 6)
    assert heat.watched_at.utcoffset().total_seconds() == 0
    plain = next(f for f in facts if f.title == "No Poster")
    assert plain.poster is None
    assert plain.watched_at is None
    assert plain.play_count == 1


async def test_episode_uses_series_ids_and_numbers(settings: Settings):
    with respx.mock() as router:
        mock_items(
            router,
            played={"Items": [], "TotalRecordCount": 0},
            resumable=load("resumable.json"),
            series=load("series.json"),
        )
        source = JellyfinSource(settings)
        facts = await source.watched(ALICE)
        await source.aclose()
    assert len(facts) == 1
    ep = facts[0]
    assert ep.kind == "episode"
    assert ep.ids == ExternalIds(tmdb=1396, tvdb=81189)
    assert (ep.season, ep.episode) == (1, 3)
    assert ep.show_title == "Breaking Bad"
    assert ep.poster == "jellyfin:s-bb:tagbb"
    assert ep.runtime_minutes == 1


async def test_episode_without_numbers_skipped_and_dedup(settings: Settings):
    bad = {"Id": "e9", "Name": "Special", "Type": "Episode", "SeriesId": "s-bb",
           "UserData": {"Played": True, "PlayCount": 1}}
    dup = load("played.json")["Items"][0]
    with respx.mock() as router:
        mock_items(
            router,
            played={"Items": [bad, dup], "TotalRecordCount": 2},
            resumable={"Items": [dup], "TotalRecordCount": 1},
            series=load("series.json"),
        )
        source = JellyfinSource(settings)
        facts = await source.watched(ALICE)
        await source.aclose()
    assert [f.title for f in facts] == ["Heat"]


async def test_pagination_follows_start_index(settings: Settings):
    def item(i: int) -> dict:
        return {"Id": f"m{i}", "Name": f"Movie {i}", "Type": "Movie",
                "ProviderIds": {"Tmdb": str(i + 1)}, "UserData": {"Played": True, "PlayCount": 1}}

    seen: list[tuple[str | None, str | None]] = []

    def played(params):
        seen.append((params.get("StartIndex"), params.get("Limit")))
        start = int(params.get("StartIndex", "0"))
        items = [item(i) for i in range(2000)] if start == 0 else [item(2000)]
        return page(items, 2001)

    with respx.mock() as router:
        mock_items(
            router,
            played=played,
            resumable={"Items": [], "TotalRecordCount": 0},
            series={"Items": [], "TotalRecordCount": 0},
        )
        source = JellyfinSource(settings)
        facts = await source.watched(ALICE)
        await source.aclose()
    assert len(facts) == 2001
    assert seen == [("0", "2000"), ("2000", "2000")]


async def test_auth_header_is_mediabrowser(settings: Settings):
    with respx.mock() as router:
        route = router.get(f"{BASE}/Users").mock(return_value=httpx.Response(200, json=[]))
        source = JellyfinSource(settings)
        await source.accounts()
        await source.aclose()
    auth = route.calls.last.request.headers["Authorization"]
    assert auth.startswith('MediaBrowser Client="Divanarr"')
    assert 'Token="jellyfin-key"' in auth


async def test_seasons_counts_distinct_and_skips_specials(settings: Settings):
    def ep(i: str, series: str, season: int, num: int) -> dict:
        return {"Id": i, "Type": "Episode", "SeriesId": series,
                "ParentIndexNumber": season, "IndexNumber": num}

    episodes = [
        ep("a", "s-bb", 1, 1), ep("b", "s-bb", 1, 2), ep("c", "s-bb", 1, 2),
        ep("d", "s-bb", 0, 1), ep("e", "s-none", 1, 1),
        {"Id": "f", "Type": "Episode", "SeriesId": "s-bb"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("IncludeItemTypes") == "Series":
            return httpx.Response(200, json=load("series.json"))
        return page(episodes)

    with respx.mock() as router:
        router.get(f"{BASE}/Items").mock(side_effect=handler)
        source = JellyfinSource(settings)
        seasons = await source.seasons()
        await source.aclose()
    assert len(seasons) == 1
    s = seasons[0]
    assert (s.season, s.episode_count, s.source) == (1, 2, "jellyfin")
    assert s.show_ids == ExternalIds(tmdb=1396, tvdb=81189)
    assert s.show_title == "Breaking Bad"
    assert s.poster == "jellyfin:s-bb:tagbb"


async def test_aclose_closes_only_own_client(settings: Settings):
    client = httpx.AsyncClient()
    await JellyfinSource(settings, client).aclose()
    assert not client.is_closed
    await client.aclose()
    own = JellyfinSource(settings)
    await own.aclose()
    assert own._client.is_closed


def test_build_sources_only_configured(settings: Settings):
    from dataclasses import replace

    only_jf = replace(settings, plex_url=None, plex_token=None, tracearr_url=None)
    assert [s.name for s in build_sources(only_jf)] == ["jellyfin"]
    none = replace(only_jf, jellyfin_url=None)
    assert build_sources(none) == []


async def test_paged_queries_use_a_stable_sort(settings: Settings):
    with respx.mock() as router:
        mock_items(
            router,
            played=load("played.json"),
            resumable=load("resumable.json"),
            series=load("series.json"),
        )
        source = JellyfinSource(settings)
        await source.watched(ALICE)
        await source.aclose()
        calls = list(router.calls)
    assert len(calls) == 3
    assert all(c.request.url.params.get("SortBy") == "SortName,Id" for c in calls)


async def test_items_by_id_batches_and_maps_types(settings: Settings):
    ids = [f"{n:032x}" for n in range(150)]
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        batch = params["Ids"].split(",")
        items = []
        for item_id in batch:
            n = int(item_id, 16)
            kind = {0: "Movie", 1: "Series", 2: "Episode"}[n % 3]
            items.append(
                {"Id": item_id, "Type": kind, "Name": f"Item {n}", "ProviderIds": {"Tmdb": str(n + 1)}}
            )
        return page(items)

    with respx.mock() as router:
        router.get(f"{BASE}/Items").mock(side_effect=handler)
        source = JellyfinSource(settings)
        found = await source.items_by_id(ids)
        await source.aclose()

    assert [len(p["Ids"].split(",")) for p in seen] == [100, 50]
    assert all(p["Recursive"] == "true" and p["Fields"] == "ProviderIds" for p in seen)
    assert found[ids[0]] == ("movie", ExternalIds(tmdb=1), "Item 0")
    assert found[ids[1]] == ("series", ExternalIds(tmdb=2), "Item 1")
    assert ids[2] not in found  # an Episode is not a rule target
    assert len(found) == 100


async def test_items_by_id_with_no_ids_makes_no_request(settings: Settings):
    with respx.mock() as router:
        source = JellyfinSource(settings)
        assert await source.items_by_id([]) == {}
        await source.aclose()
    assert not router.calls


async def test_jellyfin_library_lists_unwatched_items_with_show_ids(settings: Settings):
    movies = [
        {"Id": "m1", "Type": "Movie", "Name": "Seen", "ProviderIds": {"Tmdb": "603"}},
        {"Id": "m2", "Type": "Movie", "Name": "Unseen", "ProviderIds": {"Tmdb": "13"}},
    ]
    episodes = [
        {"Id": "e1", "Type": "Episode", "SeriesId": "s-bb", "ParentIndexNumber": 1, "IndexNumber": 2},
        {"Id": "e2", "Type": "Episode", "SeriesId": "s-bb", "ParentIndexNumber": 0, "IndexNumber": 1},
        {"Id": "e3", "Type": "Episode", "SeriesId": "s-bb", "ParentIndexNumber": 1},
    ]
    seen_params: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("IncludeItemTypes") == "Series":
            return httpx.Response(200, json=load("series.json"))
        seen_params.append(params)
        assert "Filters" not in params
        return page(movies + episodes)

    with respx.mock() as router:
        router.get(f"{BASE}/Items").mock(side_effect=handler)
        source = JellyfinSource(settings)
        items = await source.library()
        await source.aclose()
    assert seen_params[0]["IncludeItemTypes"] == "Movie,Episode"
    assert seen_params[0]["Recursive"] == "true"
    assert seen_params[0]["IsMissing"] == "false"
    assert "ProviderIds" in seen_params[0]["Fields"]
    assert [(i.kind, i.ids, i.season, i.episode) for i in items] == [
        ("movie", ExternalIds(tmdb=603), None, None),
        ("movie", ExternalIds(tmdb=13), None, None),
        ("episode", ExternalIds(tmdb=1396, tvdb=81189), 1, 2),
        ("episode", ExternalIds(tmdb=1396, tvdb=81189), 0, 1),
    ]
