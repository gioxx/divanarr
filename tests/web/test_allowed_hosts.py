"""Host allow-list against DNS rebinding: unknown Host headers never reach the app."""

from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from divanarr.config import Settings
from divanarr.web.app import create_app


@pytest.fixture
def hclient(settings: Settings) -> Iterator[TestClient]:
    app = create_app(
        replace(settings, allowed_hosts=("divanarr.example.local",)),
        sources=[],
        start_background=False,
    )
    with TestClient(app, base_url="http://divanarr.example.local:8090") as c:
        yield c


def test_listed_host_with_any_port_is_served(hclient: TestClient) -> None:
    assert hclient.get("/healthz").status_code == 200
    assert hclient.get("/settings").status_code == 200


def test_unlisted_host_is_rejected_with_security_headers(hclient: TestClient) -> None:
    r = hclient.get("/settings", headers={"host": "evil.example.com"})
    assert r.status_code == 400
    assert r.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in r.headers["content-security-policy"]


def test_unlisted_host_cannot_post(hclient: TestClient) -> None:
    r = hclient.post(
        "/settings/posters/clear",
        headers={"host": "evil.example.com", "origin": "http://evil.example.com"},
    )
    assert r.status_code == 400


def test_loopback_stays_allowed_for_the_container_healthcheck(hclient: TestClient) -> None:
    for host in ("127.0.0.1:8090", "localhost:8090"):
        assert hclient.get("/healthz", headers={"host": host}).status_code == 200


def test_empty_list_accepts_any_host(client: TestClient) -> None:
    assert client.get("/healthz", headers={"host": "anything.example.com"}).status_code == 200
