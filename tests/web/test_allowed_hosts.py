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


@pytest.fixture
def dclient(settings: Settings) -> Iterator[TestClient]:
    """The default: ALLOWED_HOSTS empty."""
    app = create_app(replace(settings, allowed_hosts=()), sources=[], start_background=False)
    with TestClient(app, base_url="http://192.0.2.10:8090") as c:
        yield c


@pytest.mark.parametrize(
    "host",
    [
        "192.0.2.10:8090", "192.0.2.10", "[2001:db8::1]:8090", "[2001:db8::1]",
        "localhost", "localhost:8090", "LOCALHOST", "127.0.0.1", "127.0.0.1:8090", "[::1]:8090",
        "192.0.2.10:1", "192.0.2.10:65535",
    ],
)
def test_empty_list_accepts_ip_literals_and_localhost(dclient: TestClient, host: str) -> None:
    assert dclient.get("/healthz", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example", "evil.example:8090", "divanarr.example.local", "2001:db8::1",
        "[2001:db8::1]:x", "[evil.example]", "192.0.2.10:", "192.0.2.10:80:80", "0x7f.1",
        "192.0.2.10.evil.example", "", "[2001:db8::1]extra",
        "[fe80::1%eth0]", "[fe80::1%25eth0]:8090", "192.0.2.10:99999", "192.0.2.10:0",
        "[2001:db8::1]:65536", "localhost:0",
    ],
)
def test_empty_list_rejects_names(dclient: TestClient, host: str) -> None:
    r = dclient.get("/settings", headers={"host": host})
    assert r.status_code == 400
    assert r.headers["x-frame-options"] == "DENY"


def test_empty_list_serves_pages_on_an_ip(dclient: TestClient) -> None:
    assert dclient.get("/settings").status_code == 200


def test_empty_list_logs_the_default_at_startup(settings: Settings, caplog) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="divanarr.web")
    create_app(replace(settings, allowed_hosts=()), sources=[], start_background=False)
    assert "ALLOWED_HOSTS" in caplog.text and "IP" in caplog.text
