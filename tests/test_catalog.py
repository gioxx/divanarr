from datetime import UTC, datetime
from pathlib import Path

import pytest

from divanarr.catalog import build_catalog
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact
from divanarr.people import PeopleService

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def _t(day: int) -> datetime:
    return datetime(2026, 1, day, 20, 0, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path):
    connection = connect(tmp_path / "catalog.db")
    migrate(connection)
    yield Repo(connection)
    connection.close()


def _acc(account_id: str, source: str, username: str) -> SourceAccount:
    return SourceAccount(
        id=account_id,
        source=source,
        username=username,
        server_type="plex" if source == "plex" else "jellyfin",
        direct=source != "tracearr",
    )


def _setup(repo: Repo):
    repo.upsert_accounts(
        [
            _acc("jf-alice", "jellyfin", "alice"),
            _acc("plex-bob", "plex", "bob"),
            _acc("tr-carol", "tracearr", "carol"),
        ],
        seen_at=NOW,
    )
    people = PeopleService(repo)
    people.sync_new_accounts()
    ids = {p.name: p.id for p in people.list()}
    return people, ids


def _movie(account, title, ids, watched_at=None, plays=1, year=2020, poster=None, runtime=100):
    return WatchFact(
        account_id=account, kind="movie", title=title, year=year, ids=ids, season=None,
        episode=None, watched_at=watched_at, play_count=plays, runtime_minutes=runtime,
        rating=7.5, poster=poster, show_title=None,
    )


def _ep(account, show, show_ids, season, episode, watched_at=None, title=None, runtime=40,
        poster=None):
    return WatchFact(
        account_id=account, kind="episode", title=title or f"{show} {season}x{episode}",
        year=None, ids=show_ids, season=season, episode=episode, watched_at=watched_at,
        play_count=1, runtime_minutes=runtime, rating=None, poster=poster, show_title=show,
    )


def _season(show, show_ids, season, count, source):
    return SeasonInfo(
        show_ids=show_ids, show_title=show, season=season, episode_count=count,
        source=source, poster=None,
    )


def test_movie_watched_by_all_across_sources(repo):
    people, p = _setup(repo)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "Heat", ExternalIds(tmdb=1, imdb="tt1"),
                                           _t(3), plays=1, poster="a.jpg")])
    repo.replace_facts("plex-bob", [_movie("plex-bob", "Heat", ExternalIds(imdb="tt1"),
                                           _t(5), plays=2)])
    cat = build_catalog(repo, people)
    rows = cat.movies_watched_by_all([p["alice"], p["bob"]])
    assert len(rows) == 1
    assert rows[0].title == "Heat"
    assert rows[0].plays == {p["alice"]: 1, p["bob"]: 2}
    assert rows[0].last_watched_at == _t(5)
    assert rows[0].poster == "a.jpg"


def test_movie_missing_for_one_person_excluded(repo):
    people, p = _setup(repo)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "A", ExternalIds(tmdb=1)),
                                    _movie("jf-alice", "B", ExternalIds(tmdb=2))])
    repo.replace_facts("plex-bob", [_movie("plex-bob", "A", ExternalIds(tmdb=1))])
    cat = build_catalog(repo, people)
    rows = cat.movies_watched_by_all([p["alice"], p["bob"]])
    assert [r.title for r in rows] == ["A"]


SHOW = ExternalIds(tvdb=10)


def test_season_complete_requires_all_distinct_episodes(repo):
    people, p = _setup(repo)
    repo.replace_seasons("jellyfin", [_season("Show", SHOW, 1, 3, "jellyfin")])
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", SHOW, 1, e, _t(e)) for e in (1, 2, 3)])
    repo.replace_facts(
        "plex-bob",
        [_ep("plex-bob", "Show", SHOW, 1, 1), _ep("plex-bob", "Show", SHOW, 1, 1),
         _ep("plex-bob", "Show", SHOW, 1, 2)],
    )
    cat = build_catalog(repo, people)
    assert cat.seasons_complete_for_all([p["alice"], p["bob"]]) == []
    repo.replace_facts("plex-bob", [_ep("plex-bob", "Show", SHOW, 1, e, _t(e + 10)) for e in (1, 2, 3)])
    cat = build_catalog(repo, people)
    rows = cat.seasons_complete_for_all([p["alice"], p["bob"]])
    assert len(rows) == 1
    assert (rows[0].season, rows[0].episode_count, rows[0].runtime_minutes) == (1, 3, 120)
    assert rows[0].last_watched_at == _t(13)


def test_specials_never_counted(repo):
    people, p = _setup(repo)
    repo.replace_seasons("jellyfin", [_season("Show", SHOW, 0, 1, "jellyfin")])
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", SHOW, 0, 1)])
    cat = build_catalog(repo, people)
    assert cat.seasons_complete_for_all([p["alice"]]) == []


def test_episode_count_prefers_direct_over_tracearr(repo):
    people, p = _setup(repo)
    repo.replace_seasons("tracearr", [_season("Show", SHOW, 1, 10, "tracearr")])
    repo.replace_seasons("jellyfin", [_season("Show", SHOW, 1, 2, "jellyfin")])
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", SHOW, 1, e) for e in (1, 2)])
    cat = build_catalog(repo, people)
    rows = cat.seasons_complete_for_all([p["alice"]])
    assert [r.episode_count for r in rows] == [2]
    repo.replace_seasons("jellyfin", [])
    cat = build_catalog(repo, people)
    assert cat.seasons_complete_for_all([p["alice"]]) == []


def test_person_without_facts_yields_empty_and_reports_them(repo):
    people, p = _setup(repo)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "A", ExternalIds(tmdb=1))])
    cat = build_catalog(repo, people)
    assert cat.movies_watched_by_all([p["alice"], p["bob"]]) == []
    assert cat.seasons_complete_for_all([p["alice"], p["bob"]]) == []
    assert cat.movies_watched_by_all([]) == []
    assert cat.people_without_facts([p["alice"], p["bob"], 999]) == sorted([p["bob"], 999])


def test_titles_without_ids_excluded_from_comparison_but_in_history(repo):
    people, p = _setup(repo)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "Obscure", ExternalIds(), _t(2))])
    repo.replace_facts("plex-bob", [_movie("plex-bob", "Obscure", ExternalIds(), _t(3))])
    cat = build_catalog(repo, people)
    assert cat.movies_watched_by_all([p["alice"], p["bob"]]) == []
    items = cat.history(p["alice"])
    assert len(items) == 1
    assert items[0].title_id is None
    assert items[0].title == "Obscure"
    assert cat.titles_without_ids() == [("Obscure", "jf-alice"), ("Obscure", "plex-bob")]


def test_history_groups_episodes_into_show_items_with_sources(repo):
    people, p = _setup(repo)
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", SHOW, 1, 1, _t(1)),
                                    _ep("jf-alice", "Show", SHOW, 1, 2, _t(4))])
    repo.upsert_accounts([_acc("tr-alice", "tracearr", "alice")], seen_at=NOW)
    people.sync_new_accounts()
    repo.replace_facts("tr-alice", [_ep("tr-alice", "Show", ExternalIds(tvdb=10, tmdb=5), 1, 2, _t(6)),
                                    _movie("tr-alice", "Heat", ExternalIds(tmdb=1), _t(2))])
    cat = build_catalog(repo, people)
    items = cat.history(p["alice"])
    assert [i.kind for i in items] == ["show", "movie"]
    show = items[0]
    assert show.episodes_watched == 2
    assert show.sources == frozenset({"jellyfin", "tracearr"})
    assert show.last_watched_at == _t(6)
    assert show.title_id is not None
    assert items[1].episodes_watched == 0


def test_show_episodes_sorted_and_deduped_across_sources(repo):
    people, p = _setup(repo)
    repo.upsert_accounts([_acc("plex-alice", "plex", "alice")], seen_at=NOW)
    people.sync_new_accounts()
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", SHOW, 1, 2, _t(5)),
                                    _ep("jf-alice", "Show", SHOW, 1, 1, _t(4), title="Pilot")])
    repo.replace_facts("plex-alice", [_ep("plex-alice", "Show", SHOW, 1, 1, _t(2), title="Pilot")])
    cat = build_catalog(repo, people)
    show_id = cat.history(p["alice"])[0].title_id
    rows = cat.show_episodes(p["alice"], show_id)
    assert [(r.season, r.episode) for r in rows] == [(1, 1), (1, 2)]
    assert rows[0].sources == frozenset({"jellyfin", "plex"})
    assert rows[0].watched_at == _t(2)
    assert rows[0].title == "Pilot"
    assert cat.show_episodes(p["alice"], "nope") == []


TRACEARR_POSTER = "tracearr:/api/v1/images/proxy?url=%2Flibrary%2Fmetadata%2F1%2Fthumb%2F2"


def test_tracearr_poster_used_only_without_a_direct_poster(repo):
    people, p = _setup(repo)
    ids = ExternalIds(tmdb=1)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "Heat", ids, poster="jellyfin:direct")])
    repo.replace_facts("tr-carol", [_movie("tr-carol", "Heat", ids, poster=TRACEARR_POSTER)])
    catalog = build_catalog(repo, people)
    both = [p["alice"], p["carol"]]
    assert catalog.movies_watched_by_all(both)[0].poster == "jellyfin:direct"
    repo.replace_facts("jf-alice", [_movie("jf-alice", "Heat", ids, poster=None)])
    catalog = build_catalog(repo, people)
    assert catalog.movies_watched_by_all(both)[0].poster == TRACEARR_POSTER


def test_library_is_none_until_every_library_source_has_an_inventory(repo):
    from divanarr.library import LibraryItem

    people, _ = _setup(repo)
    assert build_catalog(repo, people).library is None
    assert build_catalog(repo, people, library_sources=["jellyfin"]).library is None
    repo.replace_library("jellyfin", [LibraryItem("movie", ExternalIds(tmdb=1))], NOW)
    assert build_catalog(repo, people, library_sources=["jellyfin"]).library is not None
    assert build_catalog(repo, people, library_sources=["jellyfin", "plex"]).library is None


def test_library_matches_episodes_on_the_whole_show_group(repo):
    from divanarr.library import LibraryItem

    people, ids = _setup(repo)
    # Alice's fact links tvdb and imdb; Carol's fact carries only tmdb and imdb.
    repo.replace_facts(
        "jf-alice", [_ep("jf-alice", "Show", ExternalIds(tvdb=7, imdb="tt0000007"), 1, 1, _t(1))]
    )
    repo.replace_facts(
        "tr-carol", [_ep("tr-carol", "Show", ExternalIds(tmdb=99, imdb="tt0000007"), 1, 2, _t(2))]
    )
    # The library knows the show only by tvdb, and holds both episodes.
    repo.replace_library(
        "jellyfin",
        [
            LibraryItem("episode", ExternalIds(tvdb=7), 1, 1),
            LibraryItem("episode", ExternalIds(tvdb=7), 1, 2),
        ],
        NOW,
    )
    catalog = build_catalog(repo, people, library_sources=["jellyfin"])
    carol = ids["carol"]
    history = catalog.history(carol, in_library_only=True)
    assert [i.title for i in history] == ["Show"]
    episodes = catalog.show_episodes(carol, history[0].title_id, in_library_only=True)
    assert [(e.season, e.episode) for e in episodes] == [(1, 2)]


def test_library_matches_seasons_on_season_info_tokens(repo):
    from divanarr.library import LibraryItem

    people, ids = _setup(repo)
    # The facts carry only tmdb; the season info links tmdb to tvdb.
    repo.replace_facts("jf-alice", [_ep("jf-alice", "Show", ExternalIds(tmdb=99), 1, 1, _t(1))])
    repo.replace_facts("plex-bob", [_ep("plex-bob", "Show", ExternalIds(tmdb=99), 1, 1, _t(2))])
    repo.replace_seasons(
        "jellyfin", [_season("Show", ExternalIds(tmdb=99, tvdb=7), 1, 1, "jellyfin")]
    )
    repo.replace_library("jellyfin", [LibraryItem("episode", ExternalIds(tvdb=7), 1, 1)], NOW)
    catalog = build_catalog(repo, people, library_sources=["jellyfin"])
    both = [ids["alice"], ids["bob"]]
    assert [r.season for r in catalog.seasons_complete_for_all(both, in_library_only=True)] == [1]
    assert [i.title for i in catalog.history(ids["alice"], in_library_only=True)] == ["Show"]


def test_library_matches_movies_on_the_whole_group(repo):
    from divanarr.library import LibraryItem

    people, ids = _setup(repo)
    repo.replace_facts("jf-alice", [_movie("jf-alice", "Film", ExternalIds(tmdb=5, imdb="tt5"))])
    repo.replace_facts("plex-bob", [_movie("plex-bob", "Film", ExternalIds(imdb="tt5"))])
    repo.replace_library("jellyfin", [LibraryItem("movie", ExternalIds(tmdb=5))], NOW)
    catalog = build_catalog(repo, people, library_sources=["jellyfin"])
    assert [i.title for i in catalog.history(ids["bob"], in_library_only=True)] == ["Film"]


def test_season_disappears_when_none_of_its_episodes_is_in_the_library(repo):
    from divanarr.library import LibraryItem

    people, ids = _setup(repo)
    show = ExternalIds(tvdb=7)
    for account in ("jf-alice", "plex-bob"):
        repo.replace_facts(
            account,
            [_ep(account, "Show", show, 1, 1, _t(1)), _ep(account, "Show", show, 2, 1, _t(2))],
        )
    repo.replace_seasons(
        "jellyfin",
        [_season("Show", show, 1, 1, "jellyfin"), _season("Show", show, 2, 1, "jellyfin")],
    )
    repo.replace_library("jellyfin", [LibraryItem("episode", show, 2, 1)], NOW)
    catalog = build_catalog(repo, people, library_sources=["jellyfin"])
    both = [ids["alice"], ids["bob"]]
    assert [r.season for r in catalog.seasons_complete_for_all(both)] == [2, 1]
    assert [r.season for r in catalog.seasons_complete_for_all(both, in_library_only=True)] == [2]


def _noid_catalog(repo, *, source_accounts, library=True, sources=("jellyfin",)):
    """Alice (jellyfin and, when asked, tracearr) with no-id facts on the given accounts."""
    from divanarr.library import LibraryItem

    people, ids = _setup(repo)
    repo.upsert_accounts([_acc("tr-alice", "tracearr", "alice")], seen_at=NOW)
    people.sync_new_accounts()
    for account in source_accounts:
        repo.replace_facts(
            account,
            [
                _movie(account, "Obscure", ExternalIds(), _t(2)),
                _ep(account, "Hidden Show", ExternalIds(), 1, 1, _t(3)),
            ],
        )
    if library:
        repo.replace_library("jellyfin", [LibraryItem("movie", ExternalIds(tmdb=1))], NOW)
    return build_catalog(repo, people, library_sources=sources), ids["alice"]


def test_history_hides_tracearr_only_noid_movie_when_switch_on(repo):
    catalog, alice = _noid_catalog(repo, source_accounts=["tr-alice"])
    assert len(catalog.history(alice)) == 2
    assert [i for i in catalog.history(alice, in_library_only=True) if i.kind == "movie"] == []


def test_history_keeps_noid_movie_with_a_plex_or_jellyfin_fact(repo):
    catalog, alice = _noid_catalog(repo, source_accounts=["jf-alice", "tr-alice"])
    kept = catalog.history(alice, in_library_only=True)
    assert {(i.kind, i.title) for i in kept} == {("movie", "Obscure"), ("show", "Hidden Show")}


def test_history_hides_tracearr_only_noid_show(repo):
    catalog, alice = _noid_catalog(repo, source_accounts=["tr-alice"])
    assert [i for i in catalog.history(alice, in_library_only=True) if i.kind == "show"] == []


def test_noid_titles_visible_when_library_is_none(repo):
    catalog, alice = _noid_catalog(repo, source_accounts=["tr-alice"], library=False)
    assert catalog.library is None
    assert len(catalog.history(alice, in_library_only=True)) == 2


def test_noid_titles_visible_when_switch_off(repo):
    catalog, alice = _noid_catalog(repo, source_accounts=["tr-alice"])
    assert catalog.library is not None
    assert len(catalog.history(alice, in_library_only=False)) == 2
