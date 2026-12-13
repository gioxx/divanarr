import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient, TraktError
from divanarr.trakt.store import SentEntry, TokenKeeper, TraktStore
from divanarr.trakt.sync import AccountResult, TraktSyncer, backlog_key

API = "https://trakt.example.local"
HISTORY = f"{API}/sync/history"
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
BASELINE = datetime(2026, 12, 1, tzinfo=UTC)
D = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)  # after the baseline
OLD = datetime(2026, 6, 1, 20, 0, tzinfo=UTC)  # before the baseline
OLDER = datetime(2026, 3, 1, 20, 0, tzinfo=UTC)


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def tsettings(settings: Settings) -> Settings:
    return replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret", trakt_api_url=API
    )


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "backlog.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


@pytest.fixture
def store(repo: Repo) -> TraktStore:
    return TraktStore(repo)


@pytest.fixture
def syncer(repo, store, tsettings) -> TraktSyncer:
    client = TraktClient(tsettings, client=httpx.AsyncClient(), sleep=_no_sleep)
    keeper = TokenKeeper(store, client, now=lambda: NOW)
    return TraktSyncer(repo, store, keeper, client, PeopleService(repo), tsettings, now=lambda: NOW)


def seed_alice(repo: Repo) -> None:
    repo.upsert_accounts(
        [SourceAccount("jellyfin:alice", "jellyfin", "alice", "jellyfin", True)], NOW
    )
    PeopleService(repo).sync_new_accounts()


def movie(tmdb, watched_at=OLD, imdb=None) -> WatchFact:
    return WatchFact(
        account_id="jellyfin:alice", kind="movie", title=f"Movie {tmdb}", year=2020,
        ids=ExternalIds(tmdb=tmdb, imdb=imdb), season=None, episode=None,
        watched_at=watched_at, play_count=1, runtime_minutes=None, rating=None, poster=None,
        show_title=None,
    )


def episode(tvdb, season, ep, watched_at=OLD) -> WatchFact:
    return WatchFact(
        account_id="jellyfin:alice", kind="episode", title=f"Episode {ep}", year=None,
        ids=ExternalIds(tvdb=tvdb), season=season, episode=ep, watched_at=watched_at,
        play_count=1, runtime_minutes=None, rating=None, poster=None, show_title="Show",
    )


def add_account(store: TraktStore, enabled: bool = True) -> int:
    acc = store.add_account("ta", Tokens("access-a", "refresh-a", NOW + timedelta(days=30)), BASELINE)
    store.set_backlog_state(acc, "pending")
    store.set_enabled(acc, enabled)
    # Shows are sent only with a rule; these are the shows the tests use.
    store.set_rule(acc, "show", frozenset({"show|tvdb:100", "show|tvdb:200"}), True)
    return acc


def ok_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json={"added": {}, "not_found": {"movies": [], "shows": []}})


WATCHED = f"{API}/sync/watched"


def mock_watched(router, movies=(), shows=()) -> None:
    router.get(f"{WATCHED}/movies").mock(return_value=httpx.Response(200, json=list(movies)))
    router.get(f"{WATCHED}/shows").mock(return_value=httpx.Response(200, json=list(shows)))


def trakt_movie(last_watched_at="2026-01-01T00:00:00.000Z", **ids) -> dict:
    return {
        "plays": 1,
        "last_watched_at": last_watched_at,
        "movie": {"title": "x", "year": 2020, "ids": {"trakt": 9, **ids}},
    }


def trakt_show(episodes, **show_ids) -> dict:
    seasons: dict[int, list[dict]] = {}
    for season, number in episodes:
        seasons.setdefault(season, []).append(
            {"number": number, "plays": 1, "last_watched_at": "2026-01-01T00:00:00.000Z"}
        )
    return {
        "plays": len(episodes),
        "last_watched_at": "2026-01-01T00:00:00.000Z",
        "show": {"title": "Show", "year": 2020, "ids": {"trakt": 5, **show_ids}},
        "seasons": [{"number": n, "episodes": eps} for n, eps in seasons.items()],
    }


def backlog_state(store: TraktStore, acc: int) -> str:
    account = store.get_account(acc)
    assert account is not None
    return account.backlog_state


def ledger(store: TraktStore, acc: int) -> list[SentEntry]:
    return store.sent_for(acc)


def keys(preview) -> set[frozenset[str]]:
    return {backlog_key(c) for c in preview}


async def preview_of(syncer: TraktSyncer, acc: int, **history):
    with respx.mock() as router:
        mock_watched(router, **history)
        return await syncer.preview_backlog(acc)


async def test_preview_sends_nothing(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2, watched_at=OLDER)])
    acc = add_account(store)

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_watched(router)
        preview = await syncer.preview_backlog(acc)

    assert post.call_count == 0
    assert [c.title for c in preview] == ["Movie 2", "Movie 1"]  # sorted by watched_at
    assert ledger(store, acc) == []
    assert backlog_state(store, acc) == "pending"


async def test_preview_works_on_a_disabled_account(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1)])
    acc = add_account(store, enabled=False)
    assert [c.title for c in await preview_of(syncer, acc)] == ["Movie 1"]


async def test_preview_uses_the_whole_watched_lists(repo, store, syncer):
    """Trakt dates a "watched on release" mark at the release date: older than any
    candidate. The whole watched list still finds it, so it is dropped."""
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2, watched_at=OLDER), episode(100, 1, 1)])
    acc = add_account(store)

    with respx.mock() as router:
        movies = router.get(f"{WATCHED}/movies").mock(
            return_value=httpx.Response(
                200, json=[trakt_movie(last_watched_at="1999-03-31T00:00:00.000Z", tmdb=2)]
            )
        )
        shows = router.get(f"{WATCHED}/shows").mock(return_value=httpx.Response(200, json=[]))
        preview = await syncer.preview_backlog(acc)

    assert sorted(c.title for c in preview) == ["Episode 1", "Movie 1"]
    for route in (movies, shows):
        assert route.call_count == 1
        assert "start_at" not in route.calls.last.request.url.params
        assert "page" not in route.calls.last.request.url.params
    assert [e.origin for e in ledger(store, acc)] == ["trakt"]


async def test_preview_without_candidates_skips_the_watched_fetch(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1, watched_at=D)])  # after the baseline only
    acc = add_account(store)
    with respx.mock(assert_all_called=False) as router:
        mock_watched(router)
        assert await syncer.preview_backlog(acc) == []
        assert not any(route.called for route in router.routes)


async def test_preview_drops_titles_already_on_trakt_and_records_them(repo, store, syncer):
    seed_alice(repo)
    held_facts = [movie(1), movie(2, imdb="tt0000002"), episode(100, 1, 1),
                  episode(100, 1, 2), episode(200, 1, 1)]
    repo.replace_facts("jellyfin:alice", held_facts)
    acc = add_account(store)
    with respx.mock():
        await syncer.run(acc)  # holds the five pre-baseline titles as baseline rows
    assert [e.origin for e in ledger(store, acc)] == ["baseline"] * 5
    # Movie 3 arrives after that run: an unrecorded pre-baseline title.
    repo.replace_facts("jellyfin:alice", [*held_facts, movie(3)])

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_watched(
            router,
            movies=[trakt_movie(imdb="tt0000002"), trakt_movie(tmdb=3)],
            shows=[trakt_show([(1, 2)], tvdb=100), trakt_show([(1, 5), (2, 1)], tvdb=200)],
        )
        preview = await syncer.preview_backlog(acc)
    assert post.call_count == 0

    assert sorted(c.title if c.kind == "movie" else f"{c.season}x{c.episode}:{sorted(c.tokens)}"
                  for c in preview) == [
        "1x1:['show|tvdb:100']", "1x1:['show|tvdb:200']", "Movie 1",
    ]
    rows = ledger(store, acc)
    trakt = [e for e in rows if e.origin == "trakt"]
    # Movie 2 and S1E2 relabelled, movie 3 recorded.
    assert sorted((e.kind, e.season, e.episode, sorted(e.tokens)) for e in trakt) == [
        ("episode", 1, 2, ["show|tvdb:100"]),
        ("movie", None, None, ["movie|imdb:tt0000002", "movie|tmdb:2"]),
        ("movie", None, None, ["movie|tmdb:3"]),
    ]
    assert len(rows) == 6  # the relabelled rows were not duplicated

    # Titles recorded as already on Trakt are never proposed again.
    again = await preview_of(syncer, acc)
    assert sorted(c.title for c in again) == ["Episode 1", "Episode 1", "Movie 1"]


async def test_preview_trakt_error_raises_and_writes_nothing(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2)])
    acc = add_account(store)

    with respx.mock() as router:
        router.get(f"{WATCHED}/movies").mock(return_value=httpx.Response(200, json=[trakt_movie(tmdb=1)]))
        router.get(f"{WATCHED}/shows").mock(return_value=httpx.Response(500))
        with pytest.raises(TraktError):
            await syncer.preview_backlog(acc)

    assert ledger(store, acc) == []


async def test_send_backlog_respects_exclusions_and_marks_done(repo, store, syncer):
    seed_alice(repo)
    held_facts = [movie(1), movie(2), episode(100, 1, 2)]
    repo.replace_facts("jellyfin:alice", held_facts)
    acc = add_account(store, enabled=False)  # an explicit action works on a disabled account
    with respx.mock():
        await syncer.run(acc)  # holds movie 1, movie 2 and S1E2 as baseline rows
    # Movie 3 and S1E1 arrive later: unrecorded pre-baseline titles.
    repo.replace_facts("jellyfin:alice", [*held_facts, movie(3), episode(100, 1, 1)])

    preview = await preview_of(syncer, acc)
    by_name = {(c.title, c.season, c.episode): c for c in preview}
    assert set(by_name) == {("Movie 1", None, None), ("Movie 2", None, None),
                            ("Movie 3", None, None), ("Episode 1", 1, 1), ("Episode 2", 1, 2)}
    held = {e.id for e in ledger(store, acc)}
    assert {by_name[("Movie 2", None, None)].ledger_id} <= held
    exclude = {backlog_key(by_name[("Movie 2", None, None)]),  # held row
               backlog_key(by_name[("Movie 3", None, None)]),  # unrecorded
               backlog_key(by_name[("Episode 1", 1, 1)])}  # unrecorded episode

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.send_backlog(acc, keys(preview), exclude)

    assert route.call_count == 1
    sent = json.loads(route.calls.last.request.content)
    assert [m["ids"] for m in sent["movies"]] == [{"tmdb": 1}]
    assert sent["shows"] == [
        {"ids": {"tvdb": 100},
         "seasons": [{"number": 1, "episodes": [{"number": 2, "watched_at": "2026-06-01T20:00:00.000Z"}]}]}
    ]
    assert result == AccountResult(True, 1, 1, [], None)
    assert backlog_state(store, acc) == "done"
    run = store.last_runs(acc)[0]
    assert run["ok"] is True and (run["sent_movies"], run["sent_episodes"]) == (1, 1)

    rows = ledger(store, acc)
    assert len(rows) == 5
    assert all(e.origin == "backlog" or "_excluded" in e.counts for e in rows)
    excluded = [e for e in rows if "_excluded" in e.counts]
    assert len(excluded) == 3
    assert {e.counts["_excluded"] for e in excluded} == {1}
    # The held movie 2 keeps its row (only the counts change); the others are new backlog rows.
    assert sorted(e.origin for e in excluded) == ["backlog", "backlog", "baseline"]
    assert {e.sent_at for e in rows if e.origin == "backlog"} == {NOW}


async def test_send_backlog_ignores_titles_not_previewed(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1)])
    acc = add_account(store)
    preview = await preview_of(syncer, acc)
    # A new pre-baseline title shows up between the preview and the send.
    repo.replace_facts("jellyfin:alice", [movie(1), movie(4)])

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.send_backlog(acc, keys(preview), set())

    assert [m["ids"] for m in json.loads(route.calls.last.request.content)["movies"]] == [
        {"tmdb": 1}
    ]
    assert (result.ok, result.sent_movies) == (True, 1)
    assert backlog_state(store, acc) == "pending"  # movie 4 still waits for a preview
    assert [sorted(e.tokens) for e in ledger(store, acc)] == [["movie|tmdb:1"]]
    assert [c.title for c in await preview_of(syncer, acc)] == ["Movie 4"]


async def test_excluded_titles_not_proposed_again(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2), episode(100, 1, 1)])
    acc = add_account(store)

    preview = await preview_of(syncer, acc)
    exclude = {backlog_key(c) for c in preview if c.title != "Movie 1"}
    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.send_backlog(acc, keys(preview), exclude)
    assert backlog_state(store, acc) == "done"

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_watched(router)
        assert await syncer.preview_backlog(acc) == []
        result = await syncer.send_backlog(acc, keys(preview), set())
        assert result.sent_movies == result.sent_episodes == 0
        assert post.call_count == 0
        # Nor does an auto run pick them up.
        await syncer.run(acc)
        assert post.call_count == 0


async def test_backlog_key_distinguishes_episodes_of_the_same_show(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [episode(100, 1, 1), episode(100, 1, 2), episode(200, 1, 1)])
    acc = add_account(store)
    preview = await preview_of(syncer, acc)
    target = next(c for c in preview if c.episode == 2)
    assert "s1e2" in backlog_key(target)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.send_backlog(acc, keys(preview), {backlog_key(target)})

    sent = json.loads(route.calls.last.request.content)
    episodes = sorted(
        (s["ids"]["tvdb"], season["number"], e["number"])
        for s in sent["shows"] for season in s["seasons"] for e in season["episodes"]
    )
    assert episodes == [(100, 1, 1), (200, 1, 1)]


async def test_send_backlog_failure_keeps_accepted_chunks_and_stays_pending(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts(
        "jellyfin:alice", [movie(n, watched_at=OLD + timedelta(minutes=n)) for n in range(1, 151)]
    )
    acc = add_account(store)
    preview = await preview_of(syncer, acc)
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return ok_response(request) if calls["n"] == 1 else httpx.Response(500)

    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=flaky)
        result = await syncer.send_backlog(acc, keys(preview), {frozenset({"movie|tmdb:150"})})

    assert result.ok is False and result.error == "server:500"
    assert result.sent_movies == 100
    rows = ledger(store, acc)
    assert len(rows) == 100  # the first chunk only; the excluded title is not written
    assert {e.origin for e in rows} == {"backlog"}
    assert backlog_state(store, acc) == "pending"
    run = store.last_runs(acc)[0]
    assert run["ok"] is False and run["error"] == "server:500" and run["sent_movies"] == 100


async def test_send_backlog_internal_error_keeps_the_real_sent_count(repo, store, syncer, monkeypatch):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2)])
    acc = add_account(store)
    preview = await preview_of(syncer, acc)

    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "set_backlog_state", broken)  # fails after the POST
    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.send_backlog(acc, keys(preview), set())

    assert result.ok is False and result.error == "internal:None"
    assert result.sent_movies == 2
    assert store.last_runs(acc)[0]["sent_movies"] == 2


async def test_run_internal_error_keeps_the_real_sent_count(repo, store, syncer, monkeypatch):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1, watched_at=D), movie(9)])  # movie 9 is held
    acc = add_account(store)
    # Recording the hold fails after movie 1 was POSTed and committed.
    monkeypatch.setattr(store, "record_sent", _fail_on_baseline(store.record_sent))
    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.run(acc)

    assert result[acc].ok is False and result[acc].error == "internal:None"
    assert result[acc].sent_movies == 1
    assert store.last_runs(acc)[0]["sent_movies"] == 1


def _fail_on_baseline(record_sent):
    def wrapper(account_id, entries):
        if any(e.origin == "baseline" for e in entries):
            raise RuntimeError("boom")
        return record_sent(account_id, entries)

    return wrapper


async def test_auto_sync_never_sends_before_baseline_even_when_pending(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), episode(100, 1, 1), movie(5, watched_at=D)])
    acc = add_account(store)
    assert backlog_state(store, acc) == "pending"

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        first = await syncer.run(acc)
        assert route.call_count == 1
        assert [m["ids"] for m in json.loads(route.calls.last.request.content)["movies"]] == [
            {"tmdb": 5}  # only the post-baseline title
        ]
        assert "shows" not in json.loads(route.calls.last.request.content)
        assert sorted(first[acc].skipped) == [
            ("Movie 1", "before_baseline"), ("Show S01E01", "before_baseline")
        ]
        assert sorted(e.origin for e in ledger(store, acc)) == ["baseline", "baseline", "sync"]

        second = await syncer.run(acc)
        assert route.call_count == 1  # the held titles are never sent automatically
        assert (second[acc].sent_movies, second[acc].sent_episodes) == (0, 0)

    assert backlog_state(store, acc) == "pending"
    assert len(ledger(store, acc)) == 3


async def test_send_backlog_skips_an_account_waiting_for_reconnect(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1)])
    acc = add_account(store)
    preview = await preview_of(syncer, acc)
    store.clear_all_tokens()
    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.send_backlog(acc, keys(preview), set())
    assert result.ok is False and result.error == "reconnect"
    assert post.call_count == 0
    assert store.last_runs(acc) == []
    assert ledger(store, acc) == []
    assert backlog_state(store, acc) == "pending"
