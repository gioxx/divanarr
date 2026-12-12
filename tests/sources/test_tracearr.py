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
from divanarr.sources.tracearr import TracearrSource

FIXTURES = Path(__file__).parent.parent / "fixtures" / "tracearr"
API = "http://tracearr.example.local/api/v2/public"
ALICE = SourceAccount(
    id="tracearr:u-alice", source="tracearr", username="alice", server_type="jellyfin", direct=False
)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


class FakeSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


async def test_accounts_paginate_with_cursor(settings: Settings):
    sleep = FakeSleep()
    with respx.mock() as router:
        route = router.get(f"{API}/users").mock(
            side_effect=[
                httpx.Response(200, json=load("users_page1.json")),
                httpx.Response(200, json=load("users_page2.json")),
            ]
        )
        source = TracearrSource(settings, sleep=sleep)
        accounts = await source.accounts()
        await source.aclose()
    assert route.calls[0].request.url.params["pageSize"] == "100"
    assert "cursor" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["cursor"] == "c2"
    assert [a.id for a in accounts] == ["tracearr:u-alice", "tracearr:u-bob"]
    assert accounts[0] == ALICE
    assert accounts[1].server_type == "plex"


async def test_removed_accounts_skipped(settings: Settings):
    with respx.mock() as router:
        page = load("users_page1.json")
        page["meta"]["nextCursor"] = None
        router.get(f"{API}/users").mock(return_value=httpx.Response(200, json=page))
        source = TracearrSource(settings, sleep=FakeSleep())
        accounts = await source.accounts()
        await source.aclose()
    assert "ghost" not in [a.username for a in accounts]


def mock_watched(router: respx.MockRouter) -> respx.Route:
    files = {
        "movie": "watched_movies.json",
        "episode": "watched_episodes.json",
        "show": "watched_shows.json",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["user_id"] == "u-alice"
        assert params["pageSize"] == "500"
        return httpx.Response(200, json=load(files[params["media_type"]]))

    return router.get(f"{API}/watched-media").mock(side_effect=handler)


async def test_watched_movies_and_episodes_mapping(settings: Settings):
    with respx.mock() as router:
        route = mock_watched(router)
        source = TracearrSource(settings, sleep=FakeSleep())
        facts = await source.watched(ALICE)
        await source.aclose()
    kinds = [(c.request.url.params["media_type"], c.request.url.params["min_state"]) for c in route.calls]
    assert kinds == [("movie", "watched"), ("episode", "watched")]
    movie, undated, episode = facts
    assert movie.kind == "movie"
    assert movie.account_id == "tracearr:u-alice"
    assert movie.ids == ExternalIds(tmdb=101, imdb="tt0000001", tvdb=None)
    assert movie.watched_at == datetime(2025, 3, 4, tzinfo=UTC)
    assert movie.play_count == 2
    assert movie.title == "Example Movie" and movie.year == 2020
    assert movie.poster == (
        "tracearr:/api/v1/images/proxy?server=11111111-2222-3333-4444-555555555555"
        "&url=%2Flibrary%2Fmetadata%2F101%2Fthumb%2F1700000000&width=300&height=450"
    )
    assert movie.runtime_minutes is None
    assert undated.watched_at is None
    assert undated.poster is None  # absolute URL to another host is never used
    assert episode.kind == "episode"
    assert episode.ids == ExternalIds(tmdb=777, imdb="tt0000777", tvdb=7770)
    assert (episode.season, episode.episode) == (1, 3)
    assert episode.show_title == "Example Show"
    assert episode.watched_at == datetime(2025, 6, 1, tzinfo=UTC)
    assert episode.poster is not None and episode.poster.startswith("tracearr:/api/v1/images/proxy?")


async def test_watched_rejects_foreign_account(settings: Settings):
    source = TracearrSource(settings, sleep=FakeSleep())
    foreign = replace(ALICE, id="plex:abc:admin", source="plex")
    with pytest.raises(ValueError):
        await source.watched(foreign)
    await source.aclose()


async def test_watched_paginates(settings: Settings):
    page1 = load("watched_movies.json")
    page1["meta"]["nextCursor"] = "next"
    empty = {"data": [], "meta": {"nextCursor": None, "pageSize": 500}}
    with respx.mock() as router:
        route = router.get(f"{API}/watched-media").mock(
            side_effect=[
                httpx.Response(200, json=page1),
                httpx.Response(200, json=load("watched_movies.json") | {"data": []}),
                httpx.Response(200, json=empty),
            ]
        )
        source = TracearrSource(settings, sleep=FakeSleep())
        facts = await source.watched(ALICE)
        await source.aclose()
    assert len(facts) == 2
    assert route.calls[1].request.url.params["cursor"] == "next"


async def test_watched_shows(settings: Settings):
    with respx.mock() as router:
        route = mock_watched(router)
        source = TracearrSource(settings, sleep=FakeSleep())
        shows = await source.watched_shows(ALICE)
        await source.aclose()
    assert route.calls[0].request.url.params["min_state"] == "partial"
    assert shows == [("sh1", ExternalIds(tmdb=777, imdb="tt0000777", tvdb=7770), "Example Show")]


async def test_show_seasons_skips_specials(settings: Settings):
    ids = ExternalIds(tmdb=777, imdb="tt0000777", tvdb=7770)
    with respx.mock() as router:
        router.get(f"{API}/media/sh1/children").mock(
            return_value=httpx.Response(200, json=load("children.json"))
        )
        source = TracearrSource(settings, sleep=FakeSleep())
        seasons = await source.show_seasons("sh1", ids, "Example Show")
        assert await source.seasons() == []
        await source.aclose()
    assert [(s.season, s.episode_count) for s in seasons] == [(1, 8), (2, 6)]
    assert all(
        s.source == "tracearr" and s.show_ids == ids and s.show_title == "Example Show" and s.poster is None
        for s in seasons
    )


async def test_retries_after_429_and_paces_on_low_remaining(settings: Settings):
    sleep = FakeSleep()
    with respx.mock() as router:
        router.get(f"{API}/users").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "2"}),
                httpx.Response(
                    200,
                    json=load("users_page2.json"),
                    headers={"x-ratelimit-remaining": "3", "x-ratelimit-reset": "7"},
                ),
            ]
        )
        source = TracearrSource(settings, sleep=sleep)
        accounts = await source.accounts()
        await source.aclose()
    assert [a.username for a in accounts] == ["bob"]
    assert sleep.calls == [2, 8]


async def test_gives_up_after_three_429(settings: Settings):
    sleep = FakeSleep()
    with respx.mock() as router:
        route = router.get(f"{API}/users").mock(
            return_value=httpx.Response(429, headers={"x-ratelimit-reset": "4"})
        )
        source = TracearrSource(settings, sleep=sleep)
        with pytest.raises(httpx.HTTPStatusError):
            await source.accounts()
        await source.aclose()
    assert route.call_count == 4
    assert sleep.calls == [4, 4, 4]


async def test_bearer_header(settings: Settings):
    with respx.mock() as router:
        route = router.get(f"{API}/users").mock(
            return_value=httpx.Response(200, json=load("users_page2.json"))
        )
        source = TracearrSource(settings, sleep=FakeSleep())
        await source.accounts()
        await source.aclose()
    assert route.calls.last.request.headers["Authorization"] == "Bearer tracearr-key"


def test_build_sources_includes_tracearr(settings: Settings):
    only = replace(settings, jellyfin_url=None, jellyfin_apikey=None, plex_url=None, plex_token=None)
    assert [s.name for s in build_sources(only)] == ["tracearr"]


async def test_client_ownership(settings: Settings):
    client = httpx.AsyncClient()
    source = TracearrSource(settings, client=client)
    await source.aclose()
    assert not client.is_closed
    await client.aclose()


async def test_paging_stops_on_a_repeated_cursor(settings: Settings, caplog):
    def page(cursor: str, user_id: str) -> dict:
        body = load("users_page2.json")
        body["data"][0]["id"] = user_id
        body["meta"]["nextCursor"] = cursor
        return body

    with respx.mock() as router:
        route = router.get(f"{API}/users").mock(
            side_effect=[
                httpx.Response(200, json=page("c1", "u-1")),
                httpx.Response(200, json=page("c2", "u-2")),
                httpx.Response(200, json=page("c1", "u-3")),
                httpx.Response(200, json=page("c9", "u-4")),
            ]
        )
        source = TracearrSource(settings, sleep=FakeSleep())
        with caplog.at_level("WARNING", logger="divanarr.sources.tracearr"):
            accounts = await source.accounts()
        await source.aclose()
    assert route.call_count == 3
    assert [a.id for a in accounts] == ["tracearr:u-1", "tracearr:u-2", "tracearr:u-3"]
    assert "repeated" in caplog.text


async def test_paging_stops_at_the_page_cap(settings: Settings, caplog, monkeypatch):
    from divanarr.sources import tracearr

    monkeypatch.setattr(tracearr, "MAX_PAGES", 3)
    counter = {"n": 0}

    def endless(request: httpx.Request) -> httpx.Response:
        counter["n"] += 1
        body = load("users_page2.json")
        body["meta"]["nextCursor"] = f"c{counter['n']}"
        return httpx.Response(200, json=body)

    with respx.mock() as router:
        route = router.get(f"{API}/users").mock(side_effect=endless)
        source = TracearrSource(settings, sleep=FakeSleep())
        with caplog.at_level("WARNING", logger="divanarr.sources.tracearr"):
            await source.accounts()
        await source.aclose()
    assert route.call_count == 3
    assert "3 pages" in caplog.text


async def test_rate_limit_sleeps_are_capped(settings: Settings):
    sleep = FakeSleep()
    with respx.mock() as router:
        router.get(f"{API}/users").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "3600"}),
                httpx.Response(429, headers={"x-ratelimit-reset": "99999"}),
                httpx.Response(
                    200,
                    json=load("users_page2.json"),
                    headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "500"},
                ),
            ]
        )
        source = TracearrSource(settings, sleep=sleep)
        await source.accounts()
        await source.aclose()
    assert sleep.calls == [120, 120, 120]


SHOW_IDS = {"sh1": ExternalIds(tmdb=777, imdb="tt0000777", tvdb=7770)}


def mock_history(router: respx.MockRouter) -> respx.Route:
    files = {"movie": "history_movies.json", "episode": "history_episodes.json"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=load(files[request.url.params["media_type"]]))

    return router.get(f"{API}/history").mock(side_effect=handler)


async def test_plays_maps_history_rows(settings: Settings):
    with respx.mock() as router:
        mock_history(router)
        source = TracearrSource(settings, sleep=FakeSleep())
        plays = await source.plays(None, SHOW_IDS)
        await source.aclose()
    movie, episode, _orphan = plays
    assert movie.play_id == "p-movie"
    assert movie.tracearr_user_id == "u-alice"
    assert movie.kind == "movie"
    assert movie.title == "Example Movie" and movie.year == 2020
    assert movie.ids == ExternalIds(tmdb=101, imdb="tt0000001", tvdb=None)
    assert movie.show_media_id is None and movie.season is None
    assert movie.started_at == datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    assert movie.stopped_at == datetime(2026, 12, 10, 21, 50, tzinfo=UTC)
    assert movie.watched is True
    assert episode.kind == "episode"
    assert episode.title == "Pilot" and episode.show_title == "Example Show"
    assert (episode.season, episode.episode) == (1, 3)
    assert episode.stopped_at is None


async def test_plays_episode_uses_show_ids_from_show_media_id(settings: Settings):
    with respx.mock() as router:
        mock_history(router)
        source = TracearrSource(settings, sleep=FakeSleep())
        _movie, episode, orphan = await source.plays(None, SHOW_IDS)
        await source.aclose()
    # the row's own episode-level ids must not leak in
    assert episode.show_media_id == "sh1"
    assert episode.ids == SHOW_IDS["sh1"]
    assert orphan.show_media_id == "sh-unknown"
    assert orphan.ids == ExternalIds()
    assert orphan.ids.is_empty()


async def test_plays_pages_with_since(settings: Settings):
    page1 = load("history_movies.json")
    page1["meta"]["nextCursor"] = "h2"
    page2 = load("history_movies.json")
    page2["data"][0]["id"] = "p-movie-2"
    since = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    with respx.mock() as router:
        route = router.get(f"{API}/history").mock(
            side_effect=[
                httpx.Response(200, json=page1),
                httpx.Response(200, json=page2),
                httpx.Response(200, json=load("history_episodes.json")),
            ]
        )
        source = TracearrSource(settings, sleep=FakeSleep())
        plays = await source.plays(since, SHOW_IDS)
        await source.aclose()
    params = [dict(c.request.url.params) for c in route.calls]
    assert [p["media_type"] for p in params] == ["movie", "movie", "episode"]
    assert all(p["watched"] == "true" and p["pageSize"] == "100" for p in params)
    assert all(p["since"] == "2026-12-08T10:00:00+00:00" for p in params)
    assert "cursor" not in params[0] and params[1]["cursor"] == "h2"
    assert [p.play_id for p in plays] == ["p-movie", "p-movie-2", "p-ep", "p-orphan"]


async def test_plays_without_since_sends_no_since(settings: Settings):
    with respx.mock() as router:
        route = mock_history(router)
        source = TracearrSource(settings, sleep=FakeSleep())
        await source.plays(None, {})
        await source.aclose()
    assert all("since" not in c.request.url.params for c in route.calls)


async def test_plays_skips_malformed_rows_and_logs_the_type(settings: Settings, caplog):
    movies = load("history_movies.json")
    good = movies["data"][0]
    movies["data"] = [
        {**good, "id": "p-no-user", "user": None},
        {**good, "id": "p-bad-date", "started_at": "secret-not-a-date"},
        {key: value for key, value in good.items() if key != "started_at"},
        good,
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["media_type"] == "movie":
            return httpx.Response(200, json=movies)
        return httpx.Response(200, json=load("history_episodes.json"))

    with respx.mock() as router:
        router.get(f"{API}/history").mock(side_effect=handler)
        source = TracearrSource(settings, sleep=FakeSleep())
        plays = await source.plays(None, SHOW_IDS)
        await source.aclose()
    assert [p.play_id for p in plays] == ["p-movie", "p-ep", "p-orphan"]
    skipped = [r for r in caplog.records if "malformed" in r.getMessage()]
    assert len(skipped) == 3
    assert all("secret-not-a-date" not in r.getMessage() for r in caplog.records)
    assert {r.getMessage().rsplit(" ", 1)[-1] for r in skipped} >= {"TypeError", "ValueError", "KeyError"}
