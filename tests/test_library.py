from datetime import UTC, datetime
from pathlib import Path

import pytest

from divanarr.db import Repo, connect, migrate
from divanarr.library import LibraryIndex, LibraryItem
from divanarr.models import ExternalIds

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "test.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


def _movie(**ids) -> LibraryItem:
    return LibraryItem(kind="movie", ids=ExternalIds(**ids), season=None, episode=None)


def _episode(season: int, episode: int, **ids) -> LibraryItem:
    return LibraryItem(kind="episode", ids=ExternalIds(**ids), season=season, episode=episode)


def test_index_matches_on_any_shared_token():
    index = LibraryIndex.from_items([_movie(imdb="tt1", tmdb=10)])
    assert index.has_movie(ExternalIds(tmdb=10))
    assert not index.has_movie(ExternalIds(tmdb=11))


def test_index_episode_and_season():
    show = ExternalIds(tvdb=5)
    index = LibraryIndex.from_items([_episode(1, 1, tvdb=5), _episode(1, 2, tvdb=5)])
    assert index.has_show(show)
    assert index.has_season(show, 1)
    assert not index.has_season(show, 2)
    assert index.has_episode(show, 1, 2)
    assert not index.has_episode(show, 1, 3)
    assert not index.has_show(ExternalIds(tvdb=6))


def test_index_never_hides_titles_without_ids():
    index = LibraryIndex.from_items([])
    nothing = ExternalIds()
    assert index.has_movie(nothing)
    assert index.has_show(nothing)
    assert index.has_season(nothing, 1)
    assert index.has_episode(nothing, 1, 1)


def test_replace_library_roundtrip_and_sources(repo: Repo):
    later = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
    with repo.transaction():
        repo.replace_library("jellyfin", [_movie(tmdb=1), _episode(1, 1, tvdb=5)], NOW)
        repo.replace_library("plex", [_movie(tmdb=2)], NOW)
    assert repo.library_sources() == {"jellyfin": (NOW, 2), "plex": (NOW, 1)}
    with repo.transaction():
        repo.replace_library("plex", [_movie(tmdb=3), _movie(tmdb=4), _movie(tmdb=5)], later)
    assert repo.library_sources() == {"jellyfin": (NOW, 2), "plex": (later, 3)}
    items = repo.library_items()
    assert len(items) == 5
    assert _movie(tmdb=1) in items
    assert _episode(1, 1, tvdb=5) in items
    assert _movie(tmdb=2) not in items


def test_index_season_and_episode_by_tokens():
    index = LibraryIndex.from_items([_episode(1, 2, tvdb=5)])
    group = ExternalIds(tvdb=5, imdb="tt9").tokens("show")
    assert index.has_season_tokens(group, 1)
    assert not index.has_season_tokens(group, 2)
    assert index.has_episode_tokens(group, 1, 2)
    assert not index.has_episode_tokens(group, 1, 1)
    assert not index.has_episode_tokens(ExternalIds(imdb="tt9").tokens("show"), 1, 2)
    assert index.has_season_tokens(set(), 9)
    assert index.has_episode_tokens(set(), 9, 9)


def test_library_rows_are_distinct_and_index_like_items(repo: Repo):
    items = [_movie(tmdb=1, imdb="tt1"), _episode(1, 1, tvdb=5), _episode(1, 2, tvdb=5)]
    with repo.transaction():
        repo.replace_library("jellyfin", items, NOW)
        repo.replace_library("plex", items, NOW)
    rows = repo.library_rows()
    assert len(rows) == 3
    from_rows = LibraryIndex.from_rows(rows)
    from_items = LibraryIndex.from_items(items)
    assert vars(from_rows) == vars(from_items)


def test_catalog_parses_the_inventory_outside_the_lock(repo: Repo, monkeypatch):
    import threading

    from divanarr import catalog as catalog_module
    from divanarr.people import PeopleService

    with repo.transaction():
        repo.replace_library("jellyfin", [_movie(tmdb=1)], NOW)
    held: list[bool] = []
    original = LibraryIndex.from_rows

    def spy(rows):
        def try_lock() -> None:
            got = repo.lock.acquire(blocking=False)
            if got:
                repo.lock.release()
            held.append(not got)

        probe = threading.Thread(target=try_lock)
        probe.start()
        probe.join()
        return original(rows)

    monkeypatch.setattr(catalog_module.LibraryIndex, "from_rows", staticmethod(spy))
    built = catalog_module.build_catalog(
        repo, PeopleService(repo), library_sources=["jellyfin"]
    )
    assert built.library is not None
    assert held == [False]
