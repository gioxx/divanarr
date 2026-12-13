from pathlib import Path

import pytest

from divanarr.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        tracearr_url="http://tracearr.example.local",
        tracearr_apikey="tracearr-key",
        jellyfin_url="http://jellyfin.example.local",
        jellyfin_apikey="jellyfin-key",
        plex_url="http://plex.example.local",
        plex_token="plex-token",
        refresh_minutes=30,
        watch_threshold=0.95,
        http_timeout=10.0,
        poster_max_height=500,
        poster_cache_ttl_hours=72,
        port=8090,
        # TestClient sends Host: testserver, which the empty default would refuse.
        allowed_hosts=("testserver",),
    )
