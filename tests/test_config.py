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
    s = load_settings({"JELLYFIN_URL": "http://j.example.local:9999/", "JELLYFIN_APIKEY": "k"})
    assert s.jellyfin_url == "http://j.example.local:9999"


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


def test_settings_trakt_defaults():
    s = load_settings({"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k"})
    assert s.mirror_window_hours == 24
    assert s.trakt_api_url == "https://api.trakt.tv"
    assert s.trakt_events is True
    assert s.has_trakt is False


def test_settings_has_trakt_needs_id_and_secret():
    base = {"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k"}
    assert not load_settings({**base, "TRAKT_CLIENT_ID": "id"}).has_trakt
    assert load_settings({**base, "TRAKT_CLIENT_ID": "id", "TRAKT_CLIENT_SECRET": "s"}).has_trakt
    assert load_settings({**base, "TRAKT_EVENTS": "false"}).trakt_events is False


def test_settings_rejects_negative_mirror_window():
    with pytest.raises(ValueError, match="MIRROR_WINDOW_HOURS"):
        load_settings({
            "JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k",
            "MIRROR_WINDOW_HOURS": "-1",
        })


def test_allowed_hosts_default_to_any():
    s = load_settings({"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k"})
    assert s.allowed_hosts == ()


def test_allowed_hosts_are_split_trimmed_and_lowercased():
    s = load_settings(
        {
            "JELLYFIN_URL": "http://j.example.local",
            "JELLYFIN_APIKEY": "k",
            "ALLOWED_HOSTS": " Divanarr.Example.local, 10.0.0.5 ,,lan.example.local ",
        }
    )
    assert s.allowed_hosts == ("divanarr.example.local", "10.0.0.5", "lan.example.local")


def test_allowed_hosts_reject_ports_and_schemes():
    for bad in ("divanarr.example.local:8090", "https://divanarr.example.local"):
        with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
            load_settings(
                {"JELLYFIN_URL": "http://j.example.local", "JELLYFIN_APIKEY": "k", "ALLOWED_HOSTS": bad}
            )
