import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.models import ExternalIds, SourceAccount
from divanarr.sources import build_sources
from divanarr.sources.plex import PlexSource

FIXTURES = Path(__file__).parent.parent / "fixtures" / "plex"
BASE = "http://plex.example.local"
ADMIN = SourceAccount(
    id="plex:abc123machine:admin",
    source="plex",
    username="alice",
    server_type="plex",
    direct=True,
)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def container(items: list[dict]) -> httpx.Response:
    return httpx.Response(200, json={"MediaContainer": {"totalSize": len(items), "Metadata": items}})


def mock_plex(router: respx.MockRouter, *, movies=None, shows=None, episodes=None) -> None:
    router.get(f"{BASE}/identity").mock(return_value=httpx.Response(200, json=load("identity.json")))
    router.get(f"{BASE}/accounts").mock(return_value=httpx.Response(200, json=load("accounts.json")))
    router.get(f"{BASE}/library/sections").mock(
        return_value=httpx.Response(200, json=load("sections.json"))
    )

    def handler(request: httpx.Request) -> httpx.Response:
        kind = request.url.params.get("type")
        assert request.url.params.get("includeGuids") == "1"
        assert request.headers["X-Plex-Container-Size"] == "1000"
        start = int(request.headers["X-Plex-Container-Start"])
        source = {"1": movies, "2": shows, "4": episodes}[kind]
        if source is None:
            raise AssertionError(f"unexpected request {request.url}")
        if callable(source):
            return source(start)
        if isinstance(source, httpx.Response):
            return source
        return httpx.Response(200, json=source)

    router.get(path__regex=r"/library/sections/\d+/all").mock(side_effect=handler)


def mock_defaults(router: respx.MockRouter) -> None:
    mock_plex(
        router, movies=load("movies.json"), shows=load("shows.json"), episodes=load("episodes.json")
    )


async def test_single_admin_account(settings: Settings):
    with respx.mock() as router:
        router.get(f"{BASE}/identity").mock(
            return_value=httpx.Response(200, json=load("identity.json"))
        )
        route = router.get(f"{BASE}/accounts").mock(
            return_value=httpx.Response(200, json=load("accounts.json"))
        )
        source = PlexSource(settings)
        accounts = await source.accounts()
        assert route.calls.last.request.headers["X-Plex-Token"] == "plex-token"
        assert route.calls.last.request.headers["Accept"] == "application/json"
        route.mock(return_value=httpx.Response(200, json={"MediaContainer": {"Account": []}}))
        fallback = await source.accounts()
        await source.aclose()
    assert accounts == [ADMIN]
    assert fallback[0].username == "plex-admin"
    assert fallback[0].id == "plex:abc123machine:admin"


async def test_movie_guid_parsing_and_viewcount(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        facts = await source.watched(ADMIN)
        await source.aclose()
    matrix = next(f for f in facts if f.title == "The Matrix")
    assert matrix.kind == "movie"
    assert matrix.ids == ExternalIds(tmdb=603, imdb="tt0133093", tvdb=169)
    assert matrix.year == 1999
    assert matrix.play_count == 2
    assert matrix.watched_at == datetime.fromtimestamp(1700000000, tz=UTC)
    assert matrix.runtime_minutes == 136
    assert matrix.rating == 8.7
    assert matrix.poster == "plex:/library/metadata/10/thumb/1"
    assert matrix.account_id == ADMIN.id
    assert matrix.season is None and matrix.show_title is None


async def test_view_offset_threshold(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        facts = await source.watched(ADMIN)
        await source.aclose()
    titles = {f.title for f in facts}
    assert "Almost Done" in titles  # 96 %
    assert "Half Way" not in titles  # 50 %
    assert "Never Seen" not in titles
    almost = next(f for f in facts if f.title == "Almost Done")
    assert almost.play_count == 1
    assert almost.rating == 6.5  # falls back to rating


async def test_episode_maps_show_guids(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        facts = await source.watched(ADMIN)
        await source.aclose()
    episodes = [f for f in facts if f.kind == "episode"]
    pilot = next(f for f in episodes if f.title == "Pilot")
    assert pilot.ids == ExternalIds(tvdb=81189, imdb="tt0903747")
    assert (pilot.season, pilot.episode) == (1, 1)
    assert pilot.show_title == "Example Show"
    assert pilot.poster == "plex:/library/metadata/100/thumb/1"
    orphan = next(f for f in episodes if f.title == "Orphan")
    assert orphan.ids.is_empty()
    assert {f.title for f in episodes} == {"Pilot", "Orphan"}  # unwatched / no numbers skipped


async def test_container_pagination(settings: Settings):
    big = [
        {"ratingKey": str(n), "title": f"m{n}", "viewCount": 1, "Guid": [{"id": f"tmdb://{n + 1}"}]}
        for n in range(1000)
    ]
    tail = [{"ratingKey": "5000", "title": "tail", "viewCount": 1, "Guid": [{"id": "tmdb://5000"}]}]
    starts: list[int] = []

    def movies(start: int) -> httpx.Response:
        starts.append(start)
        return container(big if start == 0 else tail)

    with respx.mock(assert_all_called=False) as router:
        mock_plex(router, movies=movies, shows=container([]), episodes=container([]))
        source = PlexSource(settings)
        facts = await source.watched(ADMIN)
        await source.aclose()
    assert starts == [0, 1000]
    assert len(facts) == 1001


async def test_seasons_from_cached_episode_scan(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        await source.watched(ADMIN)
        calls_before = router.calls.call_count
        seasons = await source.seasons()
        assert router.calls.call_count == calls_before
        # reset forces a fresh scan; seasons() alone scans by itself
        source.reset_cache()
        again = await source.seasons()
        assert router.calls.call_count > calls_before
        await source.aclose()
    assert seasons == again
    assert [(s.season, s.episode_count) for s in seasons] == [(1, 2), (2, 1)]
    first = seasons[0]
    assert first.show_ids == ExternalIds(tvdb=81189, imdb="tt0903747")
    assert first.show_title == "Example Show"
    assert first.source == "plex"
    assert first.poster == "plex:/library/metadata/100/thumb/1"


async def test_watched_rejects_foreign_account(settings: Settings):
    other = replace(ADMIN, id="plex:other:admin")
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        with pytest.raises(ValueError):
            await source.watched(other)
        await source.aclose()


def test_build_sources_includes_plex(settings: Settings):
    only_plex = replace(settings, jellyfin_url=None, jellyfin_apikey=None, tracearr_url=None)
    assert [s.name for s in build_sources(only_plex)] == ["plex"]


async def test_client_ownership(settings: Settings):
    client = httpx.AsyncClient()
    source = PlexSource(settings, client=client)
    await source.aclose()
    assert not client.is_closed
    await client.aclose()
    own = PlexSource(settings)
    await own.aclose()
    assert own._client.is_closed


async def test_plex_library_includes_unwatched_items(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        items = await source.library()
        await source.aclose()
    movies = [i for i in items if i.kind == "movie"]
    episodes = [i for i in items if i.kind == "episode"]
    assert [i.ids.tmdb for i in movies] == [603, 11, 12, 13]  # unwatched ones included
    show_ids = ExternalIds(imdb="tt0903747", tvdb=81189)
    assert [(i.ids, i.season, i.episode) for i in episodes] == [
        (show_ids, 1, 1),
        (show_ids, 1, 2),
        (show_ids, 0, 1),
        (ExternalIds(), 1, 1),
        (show_ids, 2, 1),
    ]


async def test_plex_library_reuses_the_episode_scan(settings: Settings):
    with respx.mock(assert_all_called=False) as router:
        mock_defaults(router)
        source = PlexSource(settings)
        await source.seasons()
        before = len(router.calls)
        await source.library()
        await source.aclose()
        episode_calls = [c for c in router.calls[before:] if c.request.url.params.get("type") == "4"]
    assert episode_calls == []


@pytest.mark.parametrize(
    ("guid", "expected"),
    [
        ("com.plexapp.agents.imdb://tt0133093?lang=en", ExternalIds(imdb="tt0133093")),
        ("com.plexapp.agents.themoviedb://603?lang=en", ExternalIds(tmdb=603)),
        ("com.plexapp.agents.thetvdb://81189/1/2?lang=en", ExternalIds(tvdb=81189)),
        ("com.plexapp.agents.thetvdb://81189?lang=en", ExternalIds(tvdb=81189)),
        ("plex://movie/5d776825880197001ec967c6", ExternalIds()),
        ("local://12", ExternalIds()),
    ],
)
def test_ids_fall_back_to_the_legacy_agent_guid(guid: str, expected: ExternalIds):
    from divanarr.sources.plex import _ids

    assert _ids({"guid": guid}) == expected
    assert _ids({"guid": guid, "Guid": []}) == expected


def test_ids_prefer_the_guid_array_over_the_legacy_guid():
    from divanarr.sources.plex import _ids

    item = {
        "guid": "com.plexapp.agents.imdb://tt1?lang=en",
        "Guid": [{"id": "tmdb://603"}],
    }
    assert _ids(item) == ExternalIds(tmdb=603)


async def test_legacy_agent_guids_reach_facts_and_inventory(settings: Settings):
    movies = [
        {
            "ratingKey": "90", "type": "movie", "title": "Old Agent",
            "guid": "com.plexapp.agents.imdb://tt0000090?lang=en", "viewCount": 1,
        }
    ]
    shows = [
        {
            "ratingKey": "91", "type": "show", "title": "Old Show",
            "guid": "com.plexapp.agents.thetvdb://91?lang=en",
        }
    ]
    episodes = [
        {
            "ratingKey": "92", "type": "episode", "title": "Pilot",
            "grandparentRatingKey": "91", "grandparentTitle": "Old Show",
            "guid": "com.plexapp.agents.thetvdb://91/1/1?lang=en",
            "parentIndex": 1, "index": 1, "viewCount": 1,
        }
    ]
    with respx.mock(assert_all_called=False) as router:
        mock_plex(
            router,
            movies={"MediaContainer": {"totalSize": 1, "Metadata": movies}},
            shows={"MediaContainer": {"totalSize": 1, "Metadata": shows}},
            episodes={"MediaContainer": {"totalSize": 1, "Metadata": episodes}},
        )
        source = PlexSource(settings)
        facts = await source.watched(ADMIN)
        items = await source.library()
        await source.aclose()
    assert sorted((f.kind, f.ids) for f in facts) == [
        ("episode", ExternalIds(tvdb=91)),
        ("movie", ExternalIds(imdb="tt0000090")),
    ]
    assert sorted((i.kind, i.ids) for i in items) == [
        ("episode", ExternalIds(tvdb=91)),
        ("movie", ExternalIds(imdb="tt0000090")),
    ]
