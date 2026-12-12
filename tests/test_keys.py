import pytest

from divanarr.keys import TitleIndex, episode_key
from divanarr.models import ExternalIds


def _index(*entries: tuple[ExternalIds, str]) -> TitleIndex:
    index = TitleIndex()
    for ids, namespace in entries:
        index.add(ids, namespace)
    index.freeze()
    return index


def test_shared_id_merges():
    index = _index(
        (ExternalIds(tvdb=81189), "show"),
        (ExternalIds(tmdb=1396, tvdb=81189), "show"),
    )
    first = index.title_id(ExternalIds(tvdb=81189), "show")
    second = index.title_id(ExternalIds(tmdb=1396, tvdb=81189), "show")
    third = index.title_id(ExternalIds(tmdb=1396), "show")
    assert first is not None
    assert first == second == third


def test_transitive_merge():
    index = _index(
        (ExternalIds(tmdb=1), "movie"),
        (ExternalIds(tmdb=1, imdb="tt2"), "movie"),
        (ExternalIds(imdb="tt2", tvdb=3), "movie"),
    )
    ids = {
        index.title_id(ExternalIds(tmdb=1), "movie"),
        index.title_id(ExternalIds(imdb="tt2"), "movie"),
        index.title_id(ExternalIds(tvdb=3), "movie"),
    }
    assert len(ids) == 1
    assert None not in ids


def test_movie_and_show_namespaces_do_not_merge():
    index = _index(
        (ExternalIds(tmdb=1399), "movie"),
        (ExternalIds(tmdb=1399), "show"),
    )
    movie_id = index.title_id(ExternalIds(tmdb=1399), "movie")
    show_id = index.title_id(ExternalIds(tmdb=1399), "show")
    assert movie_id != show_id


def test_empty_ids_have_no_title_id():
    index = _index((ExternalIds(tmdb=5), "movie"))
    assert index.title_id(ExternalIds(), "movie") is None
    assert ExternalIds(imdb="bad", tmdb=0).is_empty()
    assert not ExternalIds(tmdb=5).is_empty()


def test_tokens_normalization():
    ids = ExternalIds(tmdb=603, imdb="tt0133093", tvdb=0)
    assert ids.tokens("movie") == frozenset({"movie|tmdb:603", "movie|imdb:tt0133093"})
    assert ExternalIds(imdb="TT0133093").tokens("show") == frozenset({"show|imdb:tt0133093"})
    assert ExternalIds(imdb="xx123").tokens("show") == frozenset()
    assert ExternalIds(tmdb=-4, tvdb=-1).tokens("show") == frozenset()
    assert ExternalIds(imdb="").tokens("show") == frozenset()


def test_imdb_case_insensitive_merge():
    index = _index(
        (ExternalIds(tmdb=1, imdb="TT0133093"), "movie"),
        (ExternalIds(imdb="tt0133093", tvdb=3), "movie"),
    )
    upper = index.title_id(ExternalIds(imdb="TT0133093"), "movie")
    lower = index.title_id(ExternalIds(imdb="tt0133093"), "movie")
    assert upper == lower == "movie|imdb:tt0133093"
    assert index.title_id(ExternalIds(tvdb=3), "movie") == upper


def test_unknown_ids_return_smallest_own_token():
    index = _index((ExternalIds(tmdb=1), "movie"))
    result = index.title_id(ExternalIds(tvdb=9, imdb="tt7"), "movie")
    assert result == "movie|imdb:tt7"


def test_episode_key_format():
    assert episode_key("show|tmdb:1396", 1, 3) == "show|tmdb:1396|S01E03"


def test_ids_json_roundtrip():
    ids = ExternalIds(tmdb=1396, imdb="tt0903747", tvdb=81189)
    assert ExternalIds.from_json(ids.to_json()) == ids
    partial = ExternalIds(imdb="tt1")
    assert ExternalIds.from_json(partial.to_json()) == partial
    assert ExternalIds.from_json(ExternalIds().to_json()) == ExternalIds()


def test_title_id_before_freeze_raises():
    index = TitleIndex()
    index.add(ExternalIds(tmdb=1), "movie")
    with pytest.raises(RuntimeError):
        index.title_id(ExternalIds(tmdb=1), "movie")
