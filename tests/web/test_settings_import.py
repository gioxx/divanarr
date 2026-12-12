import io
import json
import sqlite3
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount
from divanarr.web.app import create_app

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
EXPIRES = NOW + timedelta(days=30)
MOVIE_ID = "b2" * 16
UNKNOWN_ID = "c3" * 16


class FakeJellyfin:
    name = "jellyfin"

    async def items_by_id(self, ids):
        known = {MOVIE_ID: ("movie", ExternalIds(tmdb=27205), "Invented Movie")}
        return {i: known[i] for i in ids if i in known}

    async def aclose(self) -> None:
        return None


def _zip(tmp_path: Path, *, accounts: bool = True, rules: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if accounts:
            payload = {
                "accounts": [
                    {
                        "username": "trakt-alice",
                        "access_token": "access-alice",
                        "refresh_token": "refresh-alice",
                        "expires_at": EXPIRES.timestamp(),
                    }
                ],
                "last_synced": {"trakt-alice": NOW.timestamp()},
            }
            archive.writestr("trakt_accounts.json", json.dumps(payload))
        if rules:
            path = tmp_path / "old.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE account_settings (username TEXT PRIMARY KEY, "
                "enabled INTEGER NOT NULL DEFAULT 0, last_synced REAL NOT NULL DEFAULT 0)"
            )
            conn.execute(
                "CREATE TABLE account_items (username TEXT NOT NULL, item_key TEXT NOT NULL, "
                "enabled INTEGER NOT NULL, PRIMARY KEY (username, item_key))"
            )
            conn.execute("INSERT INTO account_settings VALUES ('trakt-alice', 1, 0)")
            conn.executemany(
                "INSERT INTO account_items VALUES ('trakt-alice', ?, 1)",
                [(MOVIE_ID,), (UNKNOWN_ID,)],
            )
            conn.commit()
            conn.close()
            archive.writestr("trakt_sync.db", path.read_bytes())
    return buffer.getvalue()


@pytest.fixture
def ready(tclient: TestClient) -> TestClient:
    state = tclient.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jellyfin:u-alice", "jellyfin", "alice", "jellyfin", True)], NOW
    )
    state.people.sync_new_accounts()
    state.repo.record_run("jellyfin", NOW, NOW, True, None, 0)
    state.sources.append(FakeJellyfin())
    return tclient


def _post(client: TestClient, payload: bytes):
    return client.post(
        "/settings/import/trakt", files={"file": ("backup.zip", payload, "application/zip")}
    )


def test_import_card_renders_summary(ready: TestClient, tmp_path: Path) -> None:
    response = _post(ready, _zip(tmp_path))
    assert response.status_code == 200
    html = response.text
    assert "trakt-alice" in html
    assert 'href="/trakt"' in html
    assert UNKNOWN_ID in html  # the unmapped key sits in the collapsible list
    assert "<details" in html
    assert "access-alice" not in html and "refresh-alice" not in html
    store = ready.app.state.trakt_store
    assert [a.username for a in store.list_accounts()] == ["trakt-alice"]
    assert store.list_accounts()[0].backlog_state == "pending"
    assert "preview" in html.lower()


def test_import_warnings_are_translated(ready: TestClient, tmp_path: Path) -> None:
    ready.app.state.sources.clear()  # no Jellyfin: the Jellyfin-keyed rules are skipped
    payload = _zip(tmp_path)
    ready.cookies.set("lang", "it")
    html = _post(ready, payload).text
    assert "Jellyfin non è configurato" in html
    assert "trakt.import.warning" not in html
    ready.cookies.set("lang", "en")
    html = _post(ready, payload).text
    assert "Jellyfin is not configured" in html


def test_import_runs_under_both_locks(ready: TestClient, tmp_path: Path, monkeypatch) -> None:
    from divanarr.web import routes_settings

    seen: list[tuple[bool, bool]] = []
    original = routes_settings.import_old_backup

    async def spy(*args, **kwargs):
        state = ready.app.state
        seen.append((state.refresher._lock.locked(), state.trakt_syncer._lock.locked()))
        return await original(*args, **kwargs)

    monkeypatch.setattr(routes_settings, "import_old_backup", spy)
    assert _post(ready, _zip(tmp_path)).status_code == 200
    assert seen == [(True, True)]


def test_import_rejects_oversized_and_missing_length(ready: TestClient, monkeypatch) -> None:
    from starlette.requests import Request

    from divanarr.web import routes_settings

    chunked = ready.post(
        "/settings/import/trakt",
        content=iter([b"--x\r\n", b"--x--\r\n"]),
        headers={"content-type": "multipart/form-data; boundary=x"},
    )
    assert chunked.status_code == 411

    async def _boom(self, *args, **kwargs):
        raise AssertionError("body must not be parsed")

    monkeypatch.setattr(routes_settings, "MAX_UPLOAD_BYTES", 1024)
    monkeypatch.setattr(Request, "form", _boom)
    response = _post(ready, b"0" * 300_000)
    assert response.status_code == 400
    assert "200 MB" in response.text
    assert ready.app.state.trakt_store.list_accounts() == []


def test_import_error_shows_message(ready: TestClient, tmp_path: Path) -> None:
    response = _post(ready, _zip(tmp_path, accounts=False))
    assert response.status_code == 400
    assert 'role="alert"' in response.text
    assert "trakt_accounts.json" in response.text
    assert _post(ready, b"not a zip").status_code == 400


def test_import_card_disabled_without_trakt(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    page = client.get("/settings").text
    assert "TRAKT_CLIENT_ID" in page and "TRAKT_CLIENT_SECRET" in page
    assert 'action="/settings/import/trakt"' not in page
    response = client.post(
        "/settings/import/trakt", files={"file": ("b.zip", b"x", "application/zip")}
    )
    assert response.status_code == 404


def test_sources_card_shows_trakt_row(ready: TestClient, tmp_path: Path) -> None:
    store = ready.app.state.trakt_store
    account = store.add_account("alice", _tokens(), baseline_at=NOW)
    store.record_run(account, True, 1, 0, "{}", None)
    html = ready.get("/settings").text
    assert "Trakt" in html
    assert "1 account" in html
    assert "Last sync" in html
    assert "Listener not connected" in html
    events = ready.app.state.tracearr_events
    events._connected = True
    assert "Listener connected" in ready.get("/settings").text


def test_sources_card_trakt_row_not_configured(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    html = client.get("/settings").text
    assert "Not configured" in html


def _tokens():
    from divanarr.trakt.client import Tokens

    return Tokens("a", "r", EXPIRES)
