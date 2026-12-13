import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, Play, SourceAccount, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient
from divanarr.trakt.store import TokenKeeper, TraktStore
from divanarr.trakt.sync import AccountResult, TraktSyncer

API = "https://trakt.example.local"
HISTORY = f"{API}/sync/history"
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
BASELINE = datetime(2026, 12, 1, tzinfo=UTC)
D = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)  # after the baseline
OLD = datetime(2026, 6, 1, 20, 0, tzinfo=UTC)  # before the baseline


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def tsettings(settings: Settings) -> Settings:
    return replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret", trakt_api_url=API
    )


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "sync.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


@pytest.fixture
def store(repo: Repo) -> TraktStore:
    return TraktStore(repo)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _make_syncer(repo, store, tsettings, clock, client_cls=TraktClient) -> TraktSyncer:
    client = client_cls(tsettings, client=httpx.AsyncClient(), sleep=_no_sleep)
    keeper = TokenKeeper(store, client, now=clock)
    return TraktSyncer(repo, store, keeper, client, PeopleService(repo), tsettings, now=clock)


@pytest.fixture
def syncer(repo, store, tsettings, clock) -> TraktSyncer:
    return _make_syncer(repo, store, tsettings, clock)


def seed_accounts(repo: Repo) -> None:
    repo.upsert_accounts(
        [
            SourceAccount("jellyfin:alice", "jellyfin", "alice", "jellyfin", True),
            SourceAccount("plex:alice", "plex", "alice", "plex", True),
            SourceAccount("tracearr:t-alice", "tracearr", "alice", "jellyfin", False),
            SourceAccount("jellyfin:bob", "jellyfin", "bob", "jellyfin", False),
            SourceAccount("tracearr:t-bob", "tracearr", "bob", "jellyfin", False),
        ],
        NOW,
    )
    PeopleService(repo).sync_new_accounts()


def movie(acct, tmdb, title=None, watched_at=D, count=1) -> WatchFact:
    return WatchFact(
        account_id=acct, kind="movie", title=title or f"Movie {tmdb}", year=2020,
        ids=ExternalIds(tmdb=tmdb), season=None, episode=None, watched_at=watched_at,
        play_count=count, runtime_minutes=None, rating=None, poster=None, show_title=None,
    )


def episode(acct, tvdb, season, ep, watched_at=D) -> WatchFact:
    return WatchFact(
        account_id=acct, kind="episode", title=f"Episode {ep}", year=None,
        ids=ExternalIds(tvdb=tvdb), season=season, episode=ep, watched_at=watched_at,
        play_count=1, runtime_minutes=None, rating=None, poster=None, show_title="Show",
    )


def movie_play(play_id, user, tmdb, stopped=D) -> Play:
    return Play(
        play_id=play_id, tracearr_user_id=user, kind="movie", title=f"Movie {tmdb}",
        show_title=None, year=2020, ids=ExternalIds(tmdb=tmdb), show_media_id=None,
        season=None, episode=None, started_at=stopped - timedelta(hours=2),
        stopped_at=stopped, watched=True,
    )


def tokens(tag: str) -> Tokens:
    return Tokens(f"access-{tag}", f"refresh-{tag}", NOW + timedelta(days=30))


def ok_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        201,
        json={"added": {}, "not_found": {"movies": [], "shows": [], "seasons": [], "episodes": []}},
    )


def body(call) -> dict:
    return json.loads(call.request.content)


def ledger_rows(repo: Repo, account_id: int) -> list[dict]:
    rows = repo._conn.execute(
        "SELECT * FROM trakt_sent WHERE account_id = ? ORDER BY id", (account_id,)
    ).fetchall()
    return [dict(r) for r in rows]


async def test_sends_and_records_ledger(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice",
        [movie("jellyfin:alice", 1), movie("jellyfin:alice", 9, watched_at=OLD),
         episode("jellyfin:alice", 100, 1, 2)],
    )
    repo.replace_facts("jellyfin:bob", [movie("jellyfin:bob", 2)])
    repo.upsert_plays([movie_play("p1", "t-alice", 3), movie_play("p2", "t-bob", 4)])
    acc = store.add_account("ta", tokens("a"), BASELINE)
    store.set_rule(acc, "show", frozenset({"show|tvdb:100"}), True)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        results = await syncer.run()

    assert route.call_count == 1
    sent = body(route.calls.last)
    assert sorted(m["ids"]["tmdb"] for m in sent["movies"]) == [1, 3]  # not bob's 2 and 4
    assert sent["shows"] == [
        {"ids": {"tvdb": 100},
         "seasons": [{"number": 1, "episodes": [{"number": 2, "watched_at": "2026-12-05T20:00:00.000Z"}]}]}
    ]
    assert route.calls.last.request.headers["authorization"] == "Bearer access-a"
    assert results == {acc: AccountResult(True, 2, 1, [("Movie 9", "before_baseline")], None)}

    rows = ledger_rows(repo, acc)
    by_origin = sorted((r["origin"], r["kind"]) for r in rows)
    assert by_origin == [("baseline", "movie"), ("sync", "episode"), ("sync", "movie"),
                         ("sync", "movie")]
    assert {r["sent_at"] for r in rows} == {"2026-12-12T10:00:00+00:00"}
    run = store.last_runs(acc)[0]
    assert run["ok"] is True and run["error"] is None
    assert (run["sent_movies"], run["sent_episodes"]) == (2, 1)
    assert json.loads(run["skipped"]) == {
        "total": 1, "by_reason": {"before_baseline": 1}, "items": [["Movie 9", "before_baseline"]],
    }


async def test_failed_post_leaves_ledger_untouched(repo, store, syncer, caplog):
    caplog.set_level(logging.DEBUG)
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice", [movie("jellyfin:alice", 1), movie("jellyfin:alice", 9, watched_at=OLD)]
    )
    a = store.add_account("ta", tokens("a"), BASELINE)
    b = store.add_account("tb", tokens("b"), BASELINE)

    with respx.mock() as router:
        router.post(HISTORY, headers={"Authorization": "Bearer access-a"}).mock(
            return_value=httpx.Response(500, text="secret body access-a")
        )
        route_b = router.post(HISTORY, headers={"Authorization": "Bearer access-b"}).mock(
            side_effect=ok_response
        )
        results = await syncer.run()

    assert results[a].ok is False
    assert results[a].error == "server:500"
    assert (results[a].sent_movies, results[a].sent_episodes) == (0, 0)
    assert [r["origin"] for r in ledger_rows(repo, a)] == ["baseline"]  # no sends; the hold is kept
    run_a = store.last_runs(a)[0]
    assert run_a["ok"] is False and run_a["error"] == "server:500"
    assert "access" not in json.dumps(run_a)
    assert "access-a" not in caplog.text and "refresh-a" not in caplog.text
    assert "secret body" not in caplog.text

    assert route_b.call_count == 1
    assert results[b].ok is True and results[b].sent_movies == 1
    assert len(ledger_rows(repo, b)) == 2


async def test_token_refresh_failure_records_error(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    expired = Tokens("access-x", "refresh-x", NOW - timedelta(minutes=1))
    acc = store.add_account("ta", expired, BASELINE)

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{API}/oauth/token").mock(return_value=httpx.Response(401))
        history = router.post(HISTORY).mock(side_effect=ok_response)
        results = await syncer.run()

    assert history.call_count == 0
    assert results[acc].error == "auth:401"
    assert ledger_rows(repo, acc) == []


async def test_network_error_records_error(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=httpx.ConnectError("down"))
        results = await syncer.run()

    assert results[acc].error == "network:None"
    assert ledger_rows(repo, acc) == []


async def test_second_run_sends_nothing(repo, store, syncer, clock):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.run()
        clock.now = NOW + timedelta(hours=1)
        results = await syncer.run()

    assert route.call_count == 1
    assert results[acc] == AccountResult(True, 0, 0, [], None)
    assert len(store.last_runs(acc)) == 2
    assert len(ledger_rows(repo, acc)) == 1


async def test_nothing_to_send_skips_token_refresh_but_records_holds(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 9, watched_at=OLD)])
    expired = Tokens("access-x", "refresh-x", NOW - timedelta(minutes=1))
    acc = store.add_account("ta", expired, BASELINE)

    with respx.mock(assert_all_called=False) as router:
        refresh = router.post(f"{API}/oauth/token").mock(return_value=httpx.Response(500))
        history = router.post(HISTORY).mock(side_effect=ok_response)
        results = await syncer.run()

    assert refresh.call_count == 0 and history.call_count == 0
    assert results[acc].ok is True
    assert [r["origin"] for r in ledger_rows(repo, acc)] == ["baseline"]


async def test_disabled_account_skipped(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)
    store.set_enabled(acc, False)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        assert await syncer.run() == {}
        assert route.call_count == 0
        assert store.last_runs(acc) == []

        results = await syncer.run(acc)  # an explicit account runs even when disabled
        assert route.call_count == 1
    assert results[acc].sent_movies == 1


async def test_chunks_of_100(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", n) for n in range(1, 151)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        results = await syncer.run()

    assert [len(body(c)["movies"]) for c in route.calls] == [100, 50]
    assert results[acc].sent_movies == 150
    assert len(ledger_rows(repo, acc)) == 150


async def test_failure_in_a_later_chunk_keeps_accepted_chunks_and_holds(repo, store, syncer):
    """Named by the plan; a failed later chunk keeps the chunks already accepted."""
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice",
        [movie("jellyfin:alice", n) for n in range(1, 151)]
        + [movie("jellyfin:alice", 999, watched_at=OLD)],
    )
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(
            side_effect=[ok_response(None), httpx.Response(502)]  # type: ignore[arg-type]
        )
        results = await syncer.run()

    assert route.call_count == 2
    assert results[acc] == AccountResult(False, 100, 0, [], "server:502")
    rows = ledger_rows(repo, acc)
    assert len(rows) == 101
    assert sorted({r["origin"] for r in rows}) == ["baseline", "sync"]  # the hold is kept
    run = store.last_runs(acc)[0]
    assert (run["ok"], run["sent_movies"], run["error"]) == (False, 100, "server:502")


async def test_failed_run_keeps_mirror_absorptions(repo, store, syncer, clock):
    seed_accounts(repo)
    acc = store.add_account("ta", tokens("a"), BASELINE)
    a_date = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1, watched_at=a_date)])
        await syncer.run()  # A is sent
        assert route.call_count == 1

        # Within the mirror window: Plex mirrors A, and B's POST fails.
        clock.now = NOW + timedelta(hours=1)
        repo.replace_facts("plex:alice", [movie("plex:alice", 1, watched_at=a_date + timedelta(hours=1))])
        repo.replace_facts(
            "jellyfin:alice",
            [movie("jellyfin:alice", 1, watched_at=a_date), movie("jellyfin:alice", 2)],
        )
        route.side_effect = [httpx.Response(502)]
        failed = await syncer.run()
        assert failed[acc].error == "server:502"
        assert route.call_count == 2
        assert [m["ids"]["tmdb"] for m in body(route.calls.last)["movies"]] == [2]

        # After the window, a successful run sends B only, never A again.
        clock.now = NOW + timedelta(hours=48)
        route.side_effect = ok_response
        results = await syncer.run()

    assert results[acc].ok is True
    assert route.call_count == 3
    assert [m["ids"]["tmdb"] for m in body(route.calls.last)["movies"]] == [2]


async def test_failed_run_records_holds_with_the_run(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice", [movie("jellyfin:alice", 1), movie("jellyfin:alice", 9, watched_at=OLD)]
    )
    acc = store.add_account("ta", tokens("a"), BASELINE)
    with respx.mock() as router:
        router.post(HISTORY).mock(return_value=httpx.Response(502))
        await syncer.run()
    assert [r["origin"] for r in ledger_rows(repo, acc)] == ["baseline"]
    assert store.last_runs(acc)[0]["error"] == "server:502"


async def test_next_run_sends_only_remaining_chunk(repo, store, syncer, clock):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", n) for n in range(1, 151)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(
            side_effect=[ok_response(None), httpx.Response(502)]  # type: ignore[arg-type]
        )
        await syncer.run()
        route.side_effect = ok_response
        clock.now = NOW + timedelta(hours=1)
        results = await syncer.run()

    assert route.call_count == 3
    assert len(body(route.calls.last)["movies"]) == 50
    assert results[acc] == AccountResult(True, 50, 0, [], None)
    assert len(ledger_rows(repo, acc)) == 150


async def test_cancel_between_chunks_keeps_committed_chunks(repo, store, tsettings, clock):
    class CancelSecond(TraktClient):
        calls = 0

        async def add_history(self, tokens, payload):
            CancelSecond.calls += 1
            if CancelSecond.calls == 2:
                raise asyncio.CancelledError
            return {"added": {}, "not_found": {}}

    syncer = _make_syncer(repo, store, tsettings, clock, client_cls=CancelSecond)
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", n) for n in range(1, 151)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with pytest.raises(asyncio.CancelledError):
        await syncer.run()

    assert len(ledger_rows(repo, acc)) == 100


async def test_auth_failure_refreshes_and_retries_once(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)
    renewed = {"access_token": "access-new", "refresh_token": "refresh-new",
               "expires_in": 7776000, "created_at": NOW.timestamp()}

    with respx.mock() as router:
        refresh = router.post(f"{API}/oauth/token").mock(
            return_value=httpx.Response(200, json=renewed)
        )
        old = router.post(HISTORY, headers={"Authorization": "Bearer access-a"}).mock(
            return_value=httpx.Response(401)
        )
        new = router.post(HISTORY, headers={"Authorization": "Bearer access-new"}).mock(
            side_effect=ok_response
        )
        results = await syncer.run()

    assert (refresh.call_count, old.call_count, new.call_count) == (1, 1, 1)
    assert results[acc] == AccountResult(True, 1, 0, [], None)
    assert store.get_account(acc).tokens.access_token == "access-new"
    assert len(ledger_rows(repo, acc)) == 1


async def test_auth_failure_twice_is_a_normal_failure(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)
    renewed = {"access_token": "access-new", "refresh_token": "refresh-new",
               "expires_in": 7776000, "created_at": NOW.timestamp()}

    with respx.mock() as router:
        refresh = router.post(f"{API}/oauth/token").mock(
            return_value=httpx.Response(200, json=renewed)
        )
        history = router.post(HISTORY).mock(return_value=httpx.Response(401))
        results = await syncer.run()

    assert (refresh.call_count, history.call_count) == (1, 2)
    assert results[acc] == AccountResult(False, 0, 0, [], "auth:401")
    assert ledger_rows(repo, acc) == []


async def test_unexpected_error_recorded_and_next_account_runs(repo, store, syncer, caplog):
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    a = store.add_account("ta", tokens("a"), BASELINE)
    b = store.add_account("tb", tokens("b"), BASELINE)
    original = store.sent_for

    def sent_for(account_id):
        if account_id == a:
            raise RuntimeError("boom")
        return original(account_id)

    store.sent_for = sent_for  # type: ignore[method-assign]

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        results = await syncer.run()

    assert results[a] == AccountResult(False, 0, 0, [], "internal:None")
    assert store.last_runs(a)[0]["error"] == "internal:None"
    assert results[b].ok is True and route.call_count == 1
    assert "access-" not in caplog.text


async def test_not_found_counted_as_sent_and_listed(repo, store, syncer, clock):
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice",
        [movie("jellyfin:alice", 1), movie("jellyfin:alice", 2, title="Lost Film"),
         episode("jellyfin:alice", 200, 1, 1)],
    )
    acc = store.add_account("ta", tokens("a"), BASELINE)
    store.set_rule(acc, "show", frozenset({"show|tvdb:200"}), True)

    def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={"added": {"movies": 1},
                  "not_found": {"movies": [{"ids": {"tmdb": 2}}],
                                "shows": [{"ids": {"tvdb": 200}}],
                                "seasons": [], "episodes": []}},
        )

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=not_found)
        results = await syncer.run()
        clock.now = NOW + timedelta(hours=1)
        await syncer.run()

    assert route.call_count == 1  # not resent on the second run
    result = results[acc]
    assert result.ok is True
    assert (result.sent_movies, result.sent_episodes) == (2, 1)
    assert sorted(result.skipped) == [("Lost Film", "not_found"), ("Show S01E01", "not_found")]
    assert [r["origin"] for r in ledger_rows(repo, acc)] == ["sync", "sync", "sync"]
    stored = json.loads(store.last_runs(acc)[1]["skipped"])["items"]
    assert sorted(map(tuple, stored)) == [("Lost Film", "not_found"), ("Show S01E01", "not_found")]


async def test_skipped_stored_capped_at_50(repo, store, syncer):
    seed_accounts(repo)
    repo.replace_facts(
        "jellyfin:alice", [movie("jellyfin:alice", n, watched_at=OLD) for n in range(1, 61)]
    )
    acc = store.add_account("ta", tokens("a"), BASELINE)

    with respx.mock():
        results = await syncer.run()

    assert len(results[acc].skipped) == 60
    stored = json.loads(store.last_runs(acc)[0]["skipped"])
    assert stored["total"] == 60 and len(stored["items"]) == 50
    assert len(ledger_rows(repo, acc)) == 60


async def test_runs_serialized(repo, store, tsettings, clock):
    active = 0
    peak = 0

    class SlowClient(TraktClient):
        async def add_history(self, tokens, payload):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            for _ in range(5):
                await asyncio.sleep(0)
            active -= 1
            return {"added": {}, "not_found": {}}

    syncer = _make_syncer(repo, store, tsettings, clock, client_cls=SlowClient)
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
    acc = store.add_account("ta", tokens("a"), BASELINE)

    first, second = await asyncio.gather(syncer.run(), syncer.run())

    assert peak == 1
    assert first[acc].sent_movies == 1
    assert second[acc].sent_movies == 0  # the second run saw the first run's ledger
    assert len(ledger_rows(repo, acc)) == 1


async def test_rewatch_then_mirror_sends_nothing_more(repo, store, syncer, clock):
    seed_accounts(repo)
    acc = store.add_account("ta", tokens("a"), BASELINE)
    d1 = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)
    d2 = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)

    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)

        # Run 1: first send.
        repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1, watched_at=d1)])
        await syncer.run()
        assert route.call_count == 1

        # Outside the window, the same family grows: a rewatch, sent as a new row.
        clock.now = NOW + timedelta(hours=48)
        repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1, watched_at=d2, count=2)])
        results = await syncer.run()
        assert route.call_count == 2
        assert results[acc].sent_movies == 1
        assert body(route.calls.last)["movies"][0]["watched_at"] == "2026-12-13T20:00:00.000Z"
        rows = ledger_rows(repo, acc)
        assert [r["origin"] for r in rows] == ["sync", "sync"]
        assert rows[1]["watched_at"] == "2026-12-13T20:00:00+00:00"

        # Within the window of the rewatch, the other family grows: a mirror.
        clock.now = NOW + timedelta(hours=49)
        repo.replace_facts("plex:alice", [movie("plex:alice", 1, watched_at=d2 + timedelta(hours=1))])
        results = await syncer.run()

    assert route.call_count == 2
    assert results[acc] == AccountResult(True, 0, 0, [], None)
    rows = ledger_rows(repo, acc)
    assert len(rows) == 2
    newest = json.loads(rows[1]["counts"])
    assert newest["plex"] == 1 and newest["jellyfin"] == 2


class OneMovieSource:
    name = "jellyfin"

    async def accounts(self):
        return [SourceAccount("jellyfin:alice", "jellyfin", "alice", "jellyfin", True)]

    async def watched(self, account):
        return [movie("jellyfin:alice", 1)]

    async def seasons(self):
        return []

    async def aclose(self):
        pass


async def test_refresh_triggers_sync_when_trakt_configured(tsettings):
    from divanarr.web.app import create_app

    app = create_app(tsettings, sources=[OneMovieSource()], start_background=False)
    with respx.mock() as router:
        route = router.post(HISTORY).mock(side_effect=ok_response)
        async with app.router.lifespan_context(app):
            acc = app.state.trakt_store.add_account(
                "ta", Tokens("access-a", "refresh-a", datetime.now(UTC) + timedelta(days=30)),
                datetime(2020, 1, 1, tzinfo=UTC),
            )
            await app.state.refresher.run()
            pending = list(app.state.tasks)
            assert len(pending) == 1
            await asyncio.gather(*pending)
            assert app.state.tasks == set()  # removed once done
            assert route.call_count == 1
            assert app.state.trakt_store.last_runs(acc)[0]["ok"] is True


async def test_no_syncer_without_trakt(settings):
    from divanarr.web.app import create_app

    app = create_app(settings, sources=[OneMovieSource()], start_background=False)
    async with app.router.lifespan_context(app):
        assert app.state.trakt_syncer is None
        await app.state.refresher.run()
        assert app.state.tasks == set()


async def test_sync_failure_in_background_is_logged(tsettings, caplog):
    from divanarr.web.app import create_app

    class Boom:
        async def run(self, account_id=None):
            raise RuntimeError("boom")

    app = create_app(tsettings, sources=[OneMovieSource()], start_background=False)
    async with app.router.lifespan_context(app):
        app.state.trakt_syncer = Boom()
        await app.state.refresher.run()
        pending = list(app.state.tasks)
        await asyncio.gather(*pending)  # does not raise
    assert "trakt sync failed" in caplog.text


def test_restore_rebinds_trakt_services(tsettings):
    from fastapi.testclient import TestClient

    from divanarr.web.app import create_app

    app = create_app(tsettings, sources=[], start_background=False)
    with TestClient(app) as client, respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        route = router.post(HISTORY).mock(side_effect=ok_response)
        state = app.state
        seed_accounts(state.repo)
        state.repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1)])
        acc = state.trakt_store.add_account(
            "ta", Tokens("access-a", "refresh-a", datetime.now(UTC) + timedelta(days=30)),
            datetime(2020, 1, 1, tzinfo=UTC),
        )
        backup = client.get("/settings/backup").content
        # Changed after the backup: the restore must bring back the old data.
        state.repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 2)])

        response = client.post(
            "/settings/restore", files={"file": ("backup.zip", backup, "application/zip")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        # A restored account has no tokens until the user reconnects it.
        assert state.trakt_store.get_account(acc).needs_reconnect
        assert client.portal.call(state.trakt_syncer.run) == {}
        state.trakt_store.save_tokens(
            acc, Tokens("access-b", "refresh-b", datetime.now(UTC) + timedelta(days=30))
        )

        results = client.portal.call(state.trakt_syncer.run)

        # The restore reset the baseline: the restored title is held, not sent.
        assert results[acc] == AccountResult(True, 0, 0, [("Movie 1", "before_baseline")], None)
        assert route.call_count == 0
        assert state.trakt_store._repo is state.repo
        assert [r["origin"] for r in ledger_rows(state.repo, acc)] == ["baseline"]


def test_restore_resets_trakt_accounts_so_nothing_is_resent(tsettings):
    from fastapi.testclient import TestClient

    from divanarr.web.app import create_app

    app = create_app(tsettings, sources=[], start_background=False)
    with TestClient(app) as client, respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        route = router.post(HISTORY).mock(side_effect=ok_response)
        state = app.state
        seed_accounts(state.repo)
        acc = state.trakt_store.add_account(
            "ta", Tokens("access-a", "refresh-a", datetime.now(UTC) + timedelta(days=30)),
            datetime(2020, 1, 1, tzinfo=UTC),
        )
        state.trakt_store.set_backlog_state(acc, "done")
        backup = client.get("/settings/backup").content  # its ledger has no title A

        watched_a = datetime.now(UTC) - timedelta(hours=2)
        state.repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1, watched_at=watched_a)])
        client.portal.call(state.trakt_syncer.run)
        assert route.call_count == 1  # A is on Trakt now

        response = client.post(
            "/settings/restore", files={"file": ("backup.zip", backup, "application/zip")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        account = state.trakt_store.get_account(acc)
        assert account.backlog_state == "pending"
        assert account.baseline_at > watched_a
        assert account.needs_reconnect
        state.trakt_store.save_tokens(
            acc, Tokens("access-b", "refresh-b", datetime.now(UTC) + timedelta(days=30))
        )

        # The next refresh brings A back; the sync must not POST it again.
        state.repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1, watched_at=watched_a)])
        results = client.portal.call(state.trakt_syncer.run)

    assert route.call_count == 1
    assert results[acc].ok is True and results[acc].sent_movies == 0


async def test_refresh_sync_tasks_coalesce(tsettings):
    from divanarr.web.app import create_app

    class Gate:
        def __init__(self) -> None:
            self.calls = 0
            self.release = asyncio.Event()

        async def run(self, account_id=None):
            self.calls += 1
            if self.calls == 1:
                await self.release.wait()
            return {}

    app = create_app(tsettings, sources=[OneMovieSource()], start_background=False)
    async with app.router.lifespan_context(app):
        gate = Gate()
        app.state.trakt_syncer = gate
        await app.state.refresher.run()
        await asyncio.sleep(0)  # the sync task starts and blocks in its first run
        assert gate.calls == 1
        for _ in range(3):
            await app.state.refresher.run()
            assert len(app.state.tasks) == 1
        gate.release.set()
        await asyncio.gather(*list(app.state.tasks))
        assert gate.calls == 2  # the first run plus one coalesced rerun
        assert app.state.tasks == set()


async def test_planning_runs_off_the_event_loop(repo, store, syncer, monkeypatch):
    import threading

    from divanarr.trakt import sync

    threads: list[str] = []
    original_plan, original_source = sync.plan_account, sync.source_data

    def plan_spy(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return original_plan(*args, **kwargs)

    def source_spy(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return original_source(*args, **kwargs)

    monkeypatch.setattr(sync, "plan_account", plan_spy)
    monkeypatch.setattr(sync, "source_data", source_spy)
    seed_accounts(repo)
    repo.replace_facts("jellyfin:alice", [movie("jellyfin:alice", 1), movie("jellyfin:alice", 9, watched_at=OLD)])
    acc = store.add_account("ta", tokens("a"), BASELINE)
    with respx.mock() as router:
        router.post(HISTORY).mock(side_effect=ok_response)
        await syncer.run()
        router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(200, json=[]))
        router.get(f"{API}/sync/watched/shows").mock(return_value=httpx.Response(200, json=[]))
        await syncer.preview_backlog(acc)

    assert len(threads) == 4  # source data and a plan, for the run and for the preview
    assert threading.main_thread().name not in threads


def test_finish_stores_the_real_total_and_reasons_beyond_the_cap(store, syncer):
    acc = store.add_account("ta", tokens("a"), BASELINE)
    skipped = [(f"R{n}", "rule") for n in range(60)] + [("X", "no_ids"), ("Y", "not_found")]
    syncer._finish(acc, [], skipped, None)
    stored = json.loads(store.last_runs(acc)[0]["skipped"])
    assert stored["total"] == 62
    assert stored["by_reason"] == {"rule": 60, "no_ids": 1, "not_found": 1}
    assert len(stored["items"]) == 50
    assert stored["items"][0] == ["R0", "rule"]
