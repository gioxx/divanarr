from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from divanarr.config import Settings
from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens
from divanarr.web.app import create_app

API = "https://trakt.example.local"
ACCESS = "access-secret-123"
REFRESH = "refresh-secret-456"
NOW = datetime.now(UTC)
TOKENS = Tokens(ACCESS, REFRESH, NOW + timedelta(days=30))
HX = {"HX-Request": "true"}


@pytest.fixture
def tsettings(settings: Settings) -> Settings:
    return replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret", trakt_api_url=API
    )


@pytest.fixture
def tclient(tsettings: Settings) -> Iterator[TestClient]:
    app = create_app(tsettings, sources=[], start_background=False)
    with TestClient(app, follow_redirects=False) as c:
        c.cookies.set("lang", "en")
        yield c


def _seed_people(client: TestClient) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    state.repo.replace_facts(
        "jf-alice",
        [
            WatchFact(
                account_id="jf-alice", kind="movie", title="The Matrix", year=1999,
                ids=ExternalIds(tmdb=603), season=None, episode=None,
                watched_at=NOW - timedelta(hours=3), play_count=1, runtime_minutes=100,
                rating=None, poster=None, show_title=None,
            ),
            WatchFact(
                account_id="jf-alice", kind="episode", title="Pilot", year=None,
                ids=ExternalIds(tvdb=5), season=1, episode=2,
                watched_at=NOW - timedelta(days=2), play_count=1, runtime_minutes=40,
                rating=None, poster=None, show_title="Some Show",
            ),
        ],
    )
    state.people.sync_new_accounts()


def _account(client: TestClient, name: str = "carol") -> int:
    return client.app.state.trakt_store.add_account(name, TOKENS, baseline_at=NOW)


def test_trakt_page_unconfigured_empty_state(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    body = client.get("/trakt").text
    assert "TRAKT_CLIENT_ID" in body and "TRAKT_CLIENT_SECRET" in body
    assert "/trakt/connect" not in body
    for path in ("/trakt/connect", "/trakt/connect/poll", "/trakt/sync", "/trakt/people",
                 "/trakt/1/enabled", "/trakt/1/sync", "/trakt/1/delete"):
        assert client.post(path, follow_redirects=False).status_code == 404


def test_trakt_page_lists_accounts_with_last_run(tclient: TestClient) -> None:
    _seed_people(tclient)
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    store.record_run(acc, True, 3, 5, "[]", None)
    bad = _account(tclient, "dave")
    store.record_run(bad, False, 0, 0, "[]", "auth:401")
    body = tclient.get("/trakt").text
    assert "carol" in body and "dave" in body
    assert "3 movies" in body and "5 episodes" in body
    assert "auth:401" in body
    assert f'action="/trakt/{acc}/sync"' in body
    assert f'href="/trakt/{acc}"' in body
    assert 'action="/trakt/sync"' in body
    assert 'action="/trakt/people"' in body
    assert "The Matrix" in body and "alice" in body
    assert "S01E02" in body and "Some Show" in body


def test_nav_has_four_items_and_trakt_current(tclient: TestClient) -> None:
    body = tclient.get("/trakt").text
    for href in ("/all", "/history", "/trakt", "/settings"):
        assert f'href="{href}"' in body
    assert body.count('class="bottom-item"') == 4
    assert 'href="/trakt" class="bottom-item" aria-current="page"' in body
    assert "grid-cols-4" in body


@respx.mock
def test_connect_returns_user_code_partial(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/code").mock(
        return_value=httpx.Response(
            200,
            json={
                "device_code": "dev-123", "user_code": "ABCD1234",
                "verification_url": "https://trakt.example.local/activate",
                "expires_in": 600, "interval": 5,
            },
        )
    )
    resp = tclient.post("/trakt/connect", headers=HX)
    assert resp.status_code == 200
    assert "ABCD1234" in resp.text
    assert 'href="https://trakt.example.local/activate"' in resp.text
    assert 'name="device_code" value="dev-123"' in resp.text
    assert 'hx-post="/trakt/connect/poll"' in resp.text
    assert "every 5s" in resp.text


@respx.mock
def test_connect_failure_shows_retry(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/code").mock(return_value=httpx.Response(500))
    resp = tclient.post("/trakt/connect", headers=HX)
    assert resp.status_code == 200
    assert 'hx-post="/trakt/connect"' in resp.text


@respx.mock
def test_poll_approved_adds_account_with_pending_backlog(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 7200,
                  "created_at": int(NOW.timestamp())},
        )
    )
    respx.get(f"{API}/users/settings").mock(
        return_value=httpx.Response(200, json={"user": {"username": "erin"}})
    )
    resp = tclient.post("/trakt/connect/poll", data={"device_code": "dev-123"}, headers=HX)
    assert resp.status_code == 200
    assert resp.headers["HX-Refresh"] == "true"
    accounts = tclient.app.state.trakt_store.list_accounts()
    assert [a.username for a in accounts] == ["erin"]
    assert accounts[0].backlog_state == "pending"
    assert ACCESS not in resp.text and REFRESH not in resp.text


@respx.mock
def test_poll_reconnect_keeps_finished_backlog(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient, "erin")
    store.set_backlog_state(acc, "done")
    respx.post(f"{API}/oauth/device/token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "n", "refresh_token": "r", "expires_in": 7200}
        )
    )
    respx.get(f"{API}/users/settings").mock(
        return_value=httpx.Response(200, json={"user": {"username": "erin"}})
    )
    tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert store.get_account(acc).backlog_state == "done"


@respx.mock
def test_poll_pending_and_denied(tclient: TestClient) -> None:
    route = respx.post(f"{API}/oauth/device/token")
    route.mock(return_value=httpx.Response(400))
    pending = tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert pending.status_code == 200
    assert "HX-Refresh" not in pending.headers
    assert 'hx-post="/trakt/connect/poll"' in pending.text
    route.mock(return_value=httpx.Response(418))
    denied = tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert 'hx-post="/trakt/connect"' in denied.text
    assert 'hx-post="/trakt/connect/poll"' not in denied.text
    assert tclient.app.state.trakt_store.list_accounts() == []


def test_enable_toggle(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    resp = tclient.post(f"/trakt/{acc}/enabled", data={"enabled": "0"})
    assert resp.status_code == 303 and resp.headers["location"] == "/trakt"
    assert store.get_account(acc).enabled is False
    resp = tclient.post(f"/trakt/{acc}/enabled", data={"enabled": "1"}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert store.get_account(acc).enabled is True
    assert tclient.post("/trakt/999/enabled", data={"enabled": "1"}).status_code == 404


@respx.mock
def test_sync_now_and_sync_all_record_runs(tclient: TestClient) -> None:
    _seed_people(tclient)
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    _account(tclient, "dave")
    respx.post(f"{API}/sync/history").mock(
        return_value=httpx.Response(200, json={"added": {"movies": 0, "episodes": 0}, "not_found": {}})
    )
    resp = tclient.post(f"/trakt/{acc}/sync", headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert len(store.last_runs(acc)) == 1
    resp = tclient.post("/trakt/sync")
    assert resp.status_code == 303
    assert len(store.last_runs(acc)) == 2
    assert tclient.post("/trakt/999/sync").status_code == 404


def test_delete_account(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    page = tclient.get("/trakt").text
    assert f'action="/trakt/{acc}/delete"' in page
    assert "data-confirm" in page
    assert tclient.post(f"/trakt/{acc}/delete").status_code == 303
    assert store.get_account(acc) is None
    assert tclient.post(f"/trakt/{acc}/delete").status_code == 404


def test_source_people_saved(tclient: TestClient) -> None:
    _seed_people(tclient)
    state = tclient.app.state
    pid = state.people.list()[0].id
    resp = tclient.post("/trakt/people", data={"person_id": [str(pid)]})
    assert resp.status_code == 303 and resp.headers["location"] == "/trakt"
    assert state.trakt_store.source_people() == [pid]
    resp = tclient.post("/trakt/people", data={"person_id": [str(pid)]}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"


def test_no_token_in_html(tclient: TestClient) -> None:
    _seed_people(tclient)
    _account(tclient)
    body = tclient.get("/trakt").text
    assert ACCESS not in body and REFRESH not in body
