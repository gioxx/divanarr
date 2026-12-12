import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact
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

    async def seasons(self):
        if self.fail_on == "seasons":
            raise RuntimeError("seasons boom")
        return list(self.season_list)

    async def aclose(self):
        pass


class FakeTracearr(FakeSource):
    def __init__(self, shows, show_seasons_map, **kw):
        super().__init__("tracearr", ["alice"], direct=False, **kw)
        self.shows = shows
        self.show_seasons_map = show_seasons_map
        self.show_season_calls: list[str] = []
        self.fail_show_seasons = False

    async def watched_shows(self, account):
        return list(self.shows)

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
