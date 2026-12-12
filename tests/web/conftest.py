from collections.abc import Iterator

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
