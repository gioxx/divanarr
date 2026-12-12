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
from divanarr.trakt.store import TokenKeeper, TraktStore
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


def ledger_rows(repo: Repo, account_id: int) -> list[dict]:
    rows = repo._conn.execute(
        "SELECT * FROM trakt_sent WHERE account_id = ? ORDER BY id", (account_id,)
    ).fetchall()
    return [{**dict(r), "counts": json.loads(r["counts"])} for r in rows]


def mock_history(router, movies=(), episodes=()) -> None:
    router.get(f"{HISTORY}/movies").mock(return_value=httpx.Response(200, json=list(movies)))
    router.get(f"{HISTORY}/episodes").mock(return_value=httpx.Response(200, json=list(episodes)))


def trakt_movie(**ids) -> dict:
    return {"id": 1, "type": "movie", "movie": {"title": "x", "ids": {"trakt": 9, **ids}}}


def trakt_episode(season, number, **show_ids) -> dict:
    return {
        "id": 2,
        "type": "episode",
        "episode": {"season": season, "number": number, "ids": {"trakt": 77, "tvdb": 999999}},
        "show": {"title": "Show", "ids": {"trakt": 5, **show_ids}},
    }


def backlog_state(store: TraktStore, acc: int) -> str:
    account = store.get_account(acc)
    assert account is not None
    return account.backlog_state


async def test_preview_sends_nothing(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2, watched_at=OLDER)])
    acc = add_account(store)

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_history(router)
        preview = await syncer.preview_backlog(acc)

    assert post.call_count == 0
    assert [c.title for c in preview] == ["Movie 2", "Movie 1"]  # sorted by watched_at
    assert ledger_rows(repo, acc) == []
    assert backlog_state(store, acc) == "pending"


async def test_preview_drops_titles_already_on_trakt_and_records_them(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts(
        "jellyfin:alice",
        [movie(1), movie(2, imdb="tt0000002"), movie(3), episode(100, 1, 1), episode(100, 1, 2),
         episode(200, 1, 1)],
    )
    acc = add_account(store)
    # An auto run holds every pre-baseline title as a baseline row; then movie 3
    # goes back to an unrecorded state, so both candidate shapes are covered.
    with respx.mock() as router:
        await syncer.run(acc)
    held = {r["id"]: r for r in ledger_rows(repo, acc)}
    assert {r["origin"] for r in held.values()} == {"baseline"}
    movie3 = next(i for i, r in held.items() if r["kind"] == "movie" and
                  repo._conn.execute("SELECT 1 FROM trakt_sent_tokens WHERE sent_id = ? "
                                     "AND token = 'movie|tmdb:3'", (i,)).fetchone())
    repo._conn.execute("DELETE FROM trakt_sent_tokens WHERE sent_id = ?", (movie3,))
    repo._conn.execute("DELETE FROM trakt_sent WHERE id = ?", (movie3,))
    repo._conn.commit()

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_history(
            router,
            movies=[trakt_movie(imdb="tt0000002"), trakt_movie(tmdb=3)],
            episodes=[trakt_episode(1, 2, tvdb=100), trakt_episode(1, 5, tvdb=200)],
        )
        preview = await syncer.preview_backlog(acc)
    assert post.call_count == 0

    assert sorted(c.title if c.kind == "movie" else f"{c.season}x{c.episode}:{sorted(c.tokens)}"
                  for c in preview) == [
        "1x1:['show|tvdb:100']", "1x1:['show|tvdb:200']", "Movie 1",
    ]
    rows = ledger_rows(repo, acc)
    trakt = [r for r in rows if r["origin"] == "trakt"]
    assert len(trakt) == 3  # movie 2 and S1E2 relabelled, movie 3 recorded
    assert sorted((r["kind"], r["season"], r["episode"]) for r in trakt) == [
        ("episode", 1, 2), ("movie", None, None), ("movie", None, None),
    ]
    assert len(rows) == 6  # the relabelled rows were not duplicated

    # Titles recorded as already on Trakt are never proposed again.
    with respx.mock() as router:
        mock_history(router)
        again = await syncer.preview_backlog(acc)
    assert sorted(c.title for c in again) == ["Episode 1", "Episode 1", "Movie 1"]


async def test_preview_trakt_error_raises_and_writes_nothing(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2)])
    acc = add_account(store)

    with respx.mock() as router:
        router.get(f"{HISTORY}/movies").mock(return_value=httpx.Response(200, json=[trakt_movie(tmdb=1)]))
        router.get(f"{HISTORY}/episodes").mock(return_value=httpx.Response(500))
        with pytest.raises(TraktError):
            await syncer.preview_backlog(acc)

    assert ledger_rows(repo, acc) == []


async def test_send_backlog_respects_exclusions_and_marks_done(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts(
        "jellyfin:alice",
        [movie(1), movie(2), episode(100, 1, 1), episode(100, 1, 2), movie(3)],
    )
    acc = add_account(store, enabled=False)  # an explicit action works on a disabled account
    with respx.mock():
        await syncer.run(acc)  # holds movie 1 and S1E2 ... everything pre-baseline
    # Movie 3 and S1E1 lose their baseline rows: unrecorded pre-baseline titles.
    for token, kind_filter in (("movie|tmdb:3", None), ("show|tvdb:100", (1, 1))):
        for r in ledger_rows(repo, acc):
            has = repo._conn.execute(
                "SELECT 1 FROM trakt_sent_tokens WHERE sent_id = ? AND token = ?", (r["id"], token)
            ).fetchone()
            if has and (kind_filter is None or (r["season"], r["episode"]) == kind_filter):
                repo._conn.execute("DELETE FROM trakt_sent_tokens WHERE sent_id = ?", (r["id"],))
                repo._conn.execute("DELETE FROM trakt_sent WHERE id = ?", (r["id"],))
    repo._conn.commit()

    with respx.mock() as router:
        mock_history(router)
        preview = await syncer.preview_backlog(acc)
    by_name = {(c.title, c.season, c.episode): c for c in preview}
    assert set(by_name) == {("Movie 1", None, None), ("Movie 2", None, None),
                            ("Movie 3", None, None), ("Episode 1", 1, 1), ("Episode 2", 1, 2)}
    exclude = {backlog_key(by_name[("Movie 2", None, None)]),  # held row
               backlog_key(by_name[("Movie 3", None, None)]),  # unrecorded
               backlog_key(by_name[("Episode 1", 1, 1)])}  # unrecorded episode

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        result = await syncer.send_backlog(acc, exclude)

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

    rows = ledger_rows(repo, acc)
    assert len(rows) == 5
    assert all(r["origin"] == "backlog" or "_excluded" in r["counts"] for r in rows)
    excluded = [r for r in rows if "_excluded" in r["counts"]]
    assert len(excluded) == 3
    assert {r["counts"]["_excluded"] for r in excluded} == {1}
    # The held movie 2 keeps its row (only the counts change); the others are new backlog rows.
    assert sorted(r["origin"] for r in excluded) == ["backlog", "backlog", "baseline"]
    assert {r["sent_at"] for r in rows if r["origin"] == "backlog"} == {"2026-12-12T10:00:00+00:00"}


async def test_excluded_titles_not_proposed_again(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [movie(1), movie(2), episode(100, 1, 1)])
    acc = add_account(store)

    with respx.mock() as router:
        mock_history(router)
        preview = await syncer.preview_backlog(acc)
    exclude = {backlog_key(c) for c in preview if c.title != "Movie 1"}
    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.send_backlog(acc, exclude)

    with respx.mock(assert_all_called=False) as router:
        post = router.post(HISTORY).mock(side_effect=ok_response)
        mock_history(router)
        assert await syncer.preview_backlog(acc) == []
        result = await syncer.send_backlog(acc, set())
        assert result.sent_movies == result.sent_episodes == 0
        assert post.call_count == 0
        # Nor does an auto run pick them up.
        await syncer.run(acc)
        assert post.call_count == 0


async def test_backlog_key_distinguishes_episodes_of_the_same_show(repo, store, syncer):
    seed_alice(repo)
    repo.replace_facts("jellyfin:alice", [episode(100, 1, 1), episode(100, 1, 2), episode(200, 1, 1)])
    acc = add_account(store)
    with respx.mock() as router:
        mock_history(router)
        preview = await syncer.preview_backlog(acc)
    target = next(c for c in preview if c.episode == 2)
    assert "s1e2" in backlog_key(target)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.send_backlog(acc, {backlog_key(target)})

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
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return ok_response(request) if calls["n"] == 1 else httpx.Response(500)

    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=flaky)
        result = await syncer.send_backlog(acc, {frozenset({"movie|tmdb:150"})})

    assert result.ok is False and result.error == "server:500"
    assert result.sent_movies == 100
    rows = ledger_rows(repo, acc)
    assert len(rows) == 100  # the first chunk only; the excluded title is not written
    assert {r["origin"] for r in rows} == {"backlog"}
    assert backlog_state(store, acc) == "pending"
    run = store.last_runs(acc)[0]
    assert run["ok"] is False and run["error"] == "server:500" and run["sent_movies"] == 100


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
        held = [r for r in ledger_rows(repo, acc) if r["origin"] == "baseline"]
        assert len(held) == 2

        second = await syncer.run(acc)
        assert route.call_count == 1  # the held titles are never sent automatically
        assert (second[acc].sent_movies, second[acc].sent_episodes) == (0, 0)

    assert backlog_state(store, acc) == "pending"
    assert len(ledger_rows(repo, acc)) == 3
