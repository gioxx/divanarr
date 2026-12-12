from pathlib import Path

import pytest

from divanarr.config import load_settings


def test_defaults():
    s = load_settings({"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k"})
    assert s.refresh_minutes == 30
    assert s.watch_threshold == 0.95
    assert s.http_timeout == 10.0
    assert s.poster_max_height == 500
    assert s.poster_cache_ttl_hours == 72
    assert s.port == 8090
    assert s.data_dir == Path("/data")
    assert s.has_jellyfin and not s.has_plex and not s.has_tracearr


def test_trailing_slash_stripped():
    s = load_settings({"JELLYFIN_URL": "http://j.example.local:8097/", "JELLYFIN_APIKEY": "k"})
    assert s.jellyfin_url == "http://j.example.local:8097"


def test_no_source_raises():
    with pytest.raises(ValueError):
        load_settings({})


@pytest.mark.parametrize("value", ["0", "1.5"])
def test_bad_threshold_raises(value):
    with pytest.raises(ValueError):
        load_settings({"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k", "WATCH_THRESHOLD": value})


def test_url_without_key_is_not_configured():
    s = load_settings({"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k",
                       "PLEX_URL": "http://p.example.local"})
    assert s.has_plex is False
