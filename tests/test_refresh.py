import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from divanarr.library import LibraryItem
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, Play, SeasonInfo, SourceAccount, WatchFact
from divanarr.people import PeopleService
from divanarr.refresh import Refresher

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "refresh.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


def _fact(account_id: str, title: str, tmdb: int) -> WatchFact:
    return WatchFact(
        account_id=account_id, kind="movie", title=title, year=2020,
        ids=ExternalIds(tmdb=tmdb), season=None, episode=None, watched_at=NOW,
        play_count=1, runtime_minutes=100, rating=None, poster=None, show_title=None,
    )


class FakeSource:
    def __init__(self, name, usernames, facts_by_user=None, seasons=None, direct=True):
        self.name = name
        self.usernames = usernames
        self.facts_by_user = facts_by_user or {}
        self.season_list = seasons or []
        self.direct = direct
        self.fail_on: str | None = None
        self.calls = 0
        self.reset_calls = 0
        self.library_items: list[LibraryItem] = []

    def reset_cache(self):
        self.reset_calls += 1

    def _account(self, username):
        return SourceAccount(
            id=f"{self.name}-{username}", source=self.name, username=username,
            server_type="plex" if self.name == "plex" else "jellyfin", direct=self.direct,
        )

    async def accounts(self):
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail_on == "accounts":
            raise RuntimeError("accounts boom")
        return [self._account(u) for u in self.usernames]

    async def watched(self, account):
        if self.fail_on == "watched" and account.username == self.usernames[-1]:
            raise RuntimeError("plex exploded")
        return list(self.facts_by_user.get(account.username, []))

    async def library(self):
        if self.fail_on == "library":
            raise RuntimeError("library boom")
        return list(self.library_items)

    async def seasons(self):
        if self.fail_on == "seasons":
            raise RuntimeError("seasons boom")
        return list(self.season_list)

    async def aclose(self):
        pass


class FakeTracearr(FakeSource):
    def __init__(self, shows, show_seasons_map, **kw):
        super().__init__("tracearr", ["alice"], direct=False, **kw)
        self.library = None  # like the real Tracearr source: no inventory
        self.shows = shows
        self.show_seasons_map = show_seasons_map
        self.show_season_calls: list[str] = []
        self.fail_show_seasons = False
        self.fail_plays = False
        self.plays_calls: list[tuple[datetime | None, dict]] = []
        self.plays_result: list[Play] = []
        self.watched_shows_calls = 0

    async def watched_shows(self, account):
        self.watched_shows_calls += 1
        return list(self.shows)

    async def plays(self, since, show_ids):
        self.plays_calls.append((since, dict(show_ids)))
        if self.fail_plays:
            raise RuntimeError("history boom")
        return list(self.plays_result)

    async def show_seasons(self, show_media_id, show_ids, show_title):
        self.show_season_calls.append(show_media_id)
        if self.fail_show_seasons:
            raise RuntimeError("children boom")
        return [
            SeasonInfo(show_ids=show_ids, show_title=show_title, season=s, episode_count=n,
                       source="tracearr", poster=None)
            for s, n in self.show_seasons_map[show_media_id]
        ]


def _make(repo, sources, done):
    return Refresher(repo, PeopleService(repo), sources, on_done=lambda: done.append(1))


async def test_run_stores_facts_accounts_and_seasons(repo):
    season = SeasonInfo(ExternalIds(tmdb=10), "Show", 1, 8, "jellyfin", None)
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "M", 1)]}, [season])
    done: list[int] = []
    report = await _make(repo, [jf], done).run()
    assert [a.id for a in repo.list_accounts()] == ["jellyfin-alice"]
    assert len(repo.all_facts()) == 1
    assert repo.all_seasons() == [season]
    assert report.per_source["jellyfin"] == (True, None, 1)
    assert repo.last_runs()["jellyfin"]["ok"] is True
    assert jf.reset_calls == 1
    assert done == [1]


async def test_failed_source_keeps_previous_facts(repo):
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "Old", 1)]})
    px = FakeSource("plex", ["alice", "bob"], {
        "alice": [_fact("plex-alice", "PA", 2)], "bob": [_fact("plex-bob", "PB", 3)]})
    done: list[int] = []
    refresher = _make(repo, [jf, px], done)
    await refresher.run()
    jf.facts_by_user = {"alice": [_fact("jellyfin-alice", "New", 4)]}
    px.facts_by_user = {"alice": [_fact("plex-alice", "Changed", 5)], "bob": []}
    px.fail_on = "watched"
    await refresher.run()
    titles = {f.account_id: f.title for f in repo.all_facts()}
    assert titles["jellyfin-alice"] == "New"
    assert titles["plex-alice"] == "PA"  # earlier account not persisted either
    assert titles["plex-bob"] == "PB"
    run = repo.last_runs()["plex"]
    assert run["ok"] is False and "plex exploded" in run["error"]
    assert done == [1, 1]


async def test_refresh_stores_inventory_with_facts(repo):
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "M", 1)]})
    jf.library_items = [
        LibraryItem("movie", ExternalIds(tmdb=1)),
        LibraryItem("movie", ExternalIds(tmdb=2)),
    ]
    tr = FakeTracearr([], {})
    await _make(repo, [jf, tr], []).run()
    assert [i.ids.tmdb for i in repo.library_items()] == [1, 2]
    assert set(repo.library_sources()) == {"jellyfin"}


async def test_inventory_failure_keeps_old_inventory_and_still_stores_facts(repo, caplog):
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "Old", 1)]})
    jf.library_items = [LibraryItem("movie", ExternalIds(tmdb=1))]
    refresher = _make(repo, [jf], [])
    await refresher.run()
    stored_at = repo.library_sources()["jellyfin"]
    jf.facts_by_user = {"alice": [_fact("jellyfin-alice", "New", 2)]}
    jf.library_items = [LibraryItem("movie", ExternalIds(tmdb=9))]
    jf.fail_on = "library"
    with caplog.at_level("WARNING", logger="divanarr.refresh"):
        report = await refresher.run()
    assert [f.title for f in repo.all_facts()] == ["New"]
    assert [i.ids.tmdb for i in repo.library_items()] == [1]
    assert repo.library_sources()["jellyfin"] == stored_at
    assert repo.last_runs()["jellyfin"]["ok"] is True
    assert report.per_source["jellyfin"] == (True, None, 1)
    warning = next(r for r in caplog.records if "inventory" in r.getMessage())
    assert warning.levelname == "WARNING" and warning.exc_info is not None


async def test_empty_inventory_with_facts_keeps_old_inventory(repo, caplog):
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "M", 1)]})
    jf.library_items = [LibraryItem("movie", ExternalIds(tmdb=1))]
    refresher = _make(repo, [jf], [])
    await refresher.run()
    jf.library_items = []
    with caplog.at_level("WARNING", logger="divanarr.refresh"):
        await refresher.run()
    assert [i.ids.tmdb for i in repo.library_items()] == [1]
    assert repo.library_sources()["jellyfin"][1] == 1
    assert repo.last_runs()["jellyfin"]["ok"] is True
    assert any(
        r.levelname == "WARNING" and "empty" in r.getMessage() for r in caplog.records
    )


async def test_empty_inventory_without_facts_is_stored(repo):
    jf = FakeSource("jellyfin", ["alice"], {"alice": [_fact("jellyfin-alice", "M", 1)]})
    jf.library_items = [LibraryItem("movie", ExternalIds(tmdb=1))]
    refresher = _make(repo, [jf], [])
    await refresher.run()
    jf.facts_by_user = {}
    jf.library_items = []
    await refresher.run()
    assert repo.library_items() == []
    assert repo.library_sources()["jellyfin"][1] == 0


async def test_concurrent_runs_share_one_execution(repo):
    jf = FakeSource("jellyfin", ["alice"])
    refresher = _make(repo, [jf], [])
    r1, r2 = await asyncio.gather(refresher.run(), refresher.run())
    assert jf.calls == 1
    assert r1 is r2
    assert refresher.running is False


async def test_tracearr_season_fallback_only_for_shows_without_direct_seasons(repo):
    direct = SeasonInfo(ExternalIds(tmdb=10), "Known", 1, 8, "jellyfin", None)
    jf = FakeSource("jellyfin", ["alice"], seasons=[direct])
    tr = FakeTracearr(
        shows=[("m1", ExternalIds(tmdb=10), "Known"), ("m2", ExternalIds(tmdb=20), "Unknown")],
        show_seasons_map={"m2": [(1, 6), (2, 4)]},
    )
    refresher = _make(repo, [jf, tr], [])
    await refresher.run()
    await refresher.run()
    assert tr.show_season_calls == ["m2", "m2"]  # once per run
    tracearr = [s for s in repo.all_seasons() if s.source == "tracearr"]
    assert sorted((s.show_title, s.season) for s in tracearr) == [("Unknown", 1), ("Unknown", 2)]


async def test_tracearr_fallback_failure_does_not_fail_run(repo):
    tr = FakeTracearr(shows=[("m2", ExternalIds(tmdb=20), "Unknown")], show_seasons_map={})
    tr.fail_show_seasons = True
    done: list[int] = []
    report = await _make(repo, [tr], done).run()
    runs = repo.last_runs()
    assert runs["tracearr"]["ok"] is True
    assert runs["tracearr-seasons"]["ok"] is False
    assert report.per_source["tracearr"][0] is True
    assert done == [1]


async def test_new_accounts_assigned_to_people(repo):
    jf = FakeSource("jellyfin", ["alice"])
    px = FakeSource("plex", ["Alice", "bob"])
    await _make(repo, [jf, px], []).run()
    people = PeopleService(repo).list()
    assert len(people) == 2
    assert sorted(len(p.accounts) for p in people) == [1, 2]


async def test_on_done_error_is_swallowed_and_loop_continues(repo):
    jf = FakeSource("jellyfin", ["alice"])

    def boom():
        raise RuntimeError("catalog")

    refresher = Refresher(repo, PeopleService(repo), [jf], on_done=boom)
    await refresher.run()
    task = asyncio.create_task(refresher.loop(1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert jf.calls == 2


async def test_paused_blocks_runs_and_waits_for_running_refresh(repo):
    refresher = Refresher(repo, PeopleService(repo), [FakeSource("plex", ["alice"])], lambda: None)
    async with refresher.paused():
        assert refresher.running
        task = asyncio.create_task(refresher.run())
        await asyncio.sleep(0.01)
        assert not task.done()
    await task
    assert not refresher.running


async def test_rebind_swaps_repo_and_people(repo, tmp_path: Path):
    refresher = Refresher(repo, PeopleService(repo), [FakeSource("plex", ["alice"])], lambda: None)
    other_conn = connect(tmp_path / "other.db")
    migrate(other_conn)
    other = Repo(other_conn)
    refresher.rebind(other, PeopleService(other))
    await refresher.run()
    assert "plex" in other.last_runs()
    assert repo.last_runs() == {}
    other_conn.close()


async def test_tracearr_seasons_run_records_seasons_fetched(repo):
    tr = FakeTracearr(
        shows=[("m2", ExternalIds(tmdb=20), "Unknown")],
        show_seasons_map={"m2": [(1, 6), (2, 4)]},
    )
    await _make(repo, [tr], []).run()
    assert repo.last_runs()["tracearr-seasons"]["facts"] == 2


async def test_readers_in_threads_never_see_a_half_written_refresh(repo):
    import threading

    old = {"alice": [_fact("jellyfin-alice", "Old A", 1)], "bob": [_fact("jellyfin-bob", "Old B", 2)]}
    new = {"alice": [_fact("jellyfin-alice", "New A", 3)], "bob": [_fact("jellyfin-bob", "New B", 4)]}
    jf = FakeSource("jellyfin", ["alice", "bob"], old)
    refresher = _make(repo, [jf], [])
    await refresher.run()
    jf.facts_by_user = new

    mid_write = threading.Event()
    reader_done = threading.Event()
    seen: list[set[str]] = []
    real_replace = repo.replace_facts

    def replace_and_pause(account_id, facts):
        real_replace(account_id, facts)
        if not mid_write.is_set():
            mid_write.set()
            # Give the reader every chance to run while the write is half done.
            reader_done.wait(timeout=0.3)

    def reader():
        mid_write.wait(timeout=5)
        seen.append({f.title for f in repo.all_facts()})
        reader_done.set()

    repo.replace_facts = replace_and_pause
    thread = threading.Thread(target=reader)
    thread.start()
    await refresher.run()
    thread.join(timeout=5)
    assert seen and seen[0] in ({"Old A", "Old B"}, {"New A", "New B"})


async def test_database_error_records_failed_run_and_later_sources_still_run(repo):
    old = _fact("jellyfin-alice", "Old", 1)
    jf = FakeSource("jellyfin", ["alice"], {"alice": [old]})
    px = FakeSource("plex", ["bob"], {"bob": [_fact("plex-bob", "PB", 2)]})
    done: list[int] = []
    refresher = _make(repo, [jf, px], done)
    await refresher.run()
    repo._conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON watch_facts WHEN NEW.title = 'Boom' "
        "BEGIN SELECT RAISE(ABORT, 'db boom'); END"
    )
    jf.facts_by_user = {"alice": [_fact("jellyfin-alice", "Boom", 3)]}
    px.facts_by_user = {"bob": [_fact("plex-bob", "PB2", 4)]}
    report = await refresher.run()
    assert report.per_source["jellyfin"][0] is False
    assert "db boom" in report.per_source["jellyfin"][1]
    assert report.per_source["plex"] == (True, None, 1)
    runs = repo.last_runs()
    assert runs["jellyfin"]["ok"] is False and runs["plex"]["ok"] is True
    titles = {f.account_id: f.title for f in repo.all_facts()}
    assert titles == {"jellyfin-alice": "Old", "plex-bob": "PB2"}
    assert done == [1, 1]


def _play(play_id: str, started: datetime, ids: ExternalIds = ExternalIds()) -> Play:
    return Play(
        play_id=play_id, tracearr_user_id="u-alice", kind="episode", title="T",
        show_title="S", year=None, ids=ids, show_media_id="m2", season=1, episode=1,
        started_at=started, stopped_at=None, watched=True,
    )


async def test_refresher_fetches_plays_incrementally(repo):
    tr = FakeTracearr(shows=[("m2", ExternalIds(tmdb=20), "Unknown")],
                      show_seasons_map={"m2": [(1, 6)]})
    latest = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    tr.plays_result = [_play("a", latest - timedelta(days=1)), _play("b", latest)]
    refresher = _make(repo, [tr], [])
    await refresher.run()
    await refresher.run()
    first, second = tr.plays_calls
    assert first[0] is None
    assert first[1] == {"m2": ExternalIds(tmdb=20)}
    assert second[0] == latest - timedelta(days=2)
    assert repo.last_runs()["tracearr-plays"]["ok"] is True
    assert repo.last_runs()["tracearr-plays"]["facts"] == 2
    assert {p.play_id for p in repo.all_plays()} == {"a", "b"}
    assert tr.watched_shows_calls == 2  # once per run, shared by seasons and plays


async def test_plays_failure_isolated(repo):
    tr = FakeTracearr(shows=[("m2", ExternalIds(tmdb=20), "Unknown")],
                      show_seasons_map={"m2": [(1, 6)]})
    tr.fail_plays = True
    done: list[int] = []
    report = await _make(repo, [tr], done).run()
    runs = repo.last_runs()
    assert runs["tracearr-plays"]["ok"] is False
    assert "history boom" in runs["tracearr-plays"]["error"]
    assert runs["tracearr"]["ok"] is True and runs["tracearr-seasons"]["ok"] is True
    assert report.per_source["tracearr"][0] is True
    assert done == [1]


async def test_plays_run_after_fallback_failure(repo):
    tr = FakeTracearr(shows=[("m2", ExternalIds(tmdb=20), "Unknown")], show_seasons_map={})
    tr.fail_show_seasons = True
    await _make(repo, [tr], []).run()
    assert repo.last_runs()["tracearr-seasons"]["ok"] is False
    assert repo.last_runs()["tracearr-plays"]["ok"] is True


async def test_plays_skipped_when_tracearr_accounts_fail(repo):
    tr = FakeTracearr(shows=[], show_seasons_map={})
    tr.fail_on = "accounts"
    await _make(repo, [tr], []).run()
    assert tr.plays_calls == []
    assert "tracearr-plays" not in repo.last_runs()


def test_upsert_plays_never_blanks_stored_ids(repo):
    t = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    full = ExternalIds(tmdb=20, imdb="tt0000020")
    repo.upsert_plays([_play("a", t, full)])
    changed = replace(_play("a", t, ExternalIds()), title="Renamed", watched=False,
                      stopped_at=t + timedelta(hours=1))
    repo.upsert_plays([changed])
    (stored,) = repo.all_plays()
    assert stored.ids == full
    assert stored.title == "Renamed" and stored.watched is False
    assert stored.stopped_at == t + timedelta(hours=1)
    repo.upsert_plays([_play("a", t, ExternalIds(tmdb=21))])
    assert repo.all_plays()[0].ids == ExternalIds(tmdb=21)
    assert repo.latest_play_started_at() == t
    assert repo.plays_since(t + timedelta(seconds=1)) == []
    assert [p.play_id for p in repo.plays_since(t)] == ["a"]


UPSTREAM = "http://192.0.2.5:32400/library/sections/1/all?type=1"


def _status_error(code: int):
    import httpx

    request = httpx.Request("GET", UPSTREAM)
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(f"Server error '{code}' for url '{UPSTREAM}'", request=request, response=response)


def _transport_error(cls):
    import httpx

    return cls(f"All connection attempts failed for {UPSTREAM}", request=httpx.Request("GET", UPSTREAM))


@pytest.mark.parametrize(
    "make, expected",
    [
        (lambda: _status_error(502), "code:http:502"),
        (lambda: _transport_error(__import__("httpx").ConnectError), "code:unreachable"),
        (lambda: _transport_error(__import__("httpx").ReadTimeout), "code:timeout"),
        (lambda: _transport_error(__import__("httpx").ConnectTimeout), "code:timeout"),
        (lambda: _transport_error(__import__("httpx").RemoteProtocolError), "code:network"),
        (lambda: RuntimeError(f"failed at {UPSTREAM} badly"), "failed at <url> badly"),
    ],
)
async def test_stored_error_never_carries_an_upstream_url(repo, make, expected, caplog):
    src = FakeSource("plex", ["alice"], {"alice": [_fact("plex-alice", "PA", 2)]})

    async def boom():
        raise make()

    src.accounts = boom
    await _make(repo, [src], []).run()
    run = repo.last_runs()["plex"]
    assert run["ok"] is False
    assert run["error"] == expected
    assert "192.0.2.5" not in run["error"]
