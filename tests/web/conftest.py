from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from divanarr.config import Settings
from divanarr.web.app import create_app
from divanarr.web.deps import render


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings, sources=[], start_background=False)

    # The real pages arrive with later tasks; this route renders the bare shell.
    @app.get("/_shell")
    def shell(request: Request):
        return render(request, "base.html")

    with TestClient(app) as test_client:
        yield test_client


TRAKT_API = "https://trakt.example.local"


@pytest.fixture
def tsettings(settings: Settings) -> Settings:
    return replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret", trakt_api_url=TRAKT_API
    )


@pytest.fixture
def tclient(tsettings: Settings) -> Iterator[TestClient]:
    app = create_app(tsettings, sources=[], start_background=False)
    with TestClient(app, follow_redirects=False) as c:
        c.cookies.set("lang", "en")
        yield c
