"""Backups never carry Trakt tokens, and every restore leaves accounts needing a reconnect."""

import io
import sqlite3
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import respx
from fastapi.testclient import TestClient

from divanarr.trakt.client import Tokens
from divanarr.trakt.store import SentEntry

ACCESS = "access-0123456789abcdef-secret"
REFRESH = "refresh-fedcba9876543210-secret"
TOKENS = Tokens(ACCESS, REFRESH, datetime.now(UTC) + timedelta(days=30))
WHEN = datetime(2026, 12, 1, tzinfo=UTC)


def _seed(client: TestClient) -> int:
    store = client.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=WHEN)
    store.set_rule(acc, "movie", frozenset({"tmdb:603"}), True)
    store.record_sent(acc, [SentEntry(
        None, "movie", frozenset({"tmdb:603"}), None, None, WHEN, {"tmdb:603": 1}, "sync", WHEN,
    )])
    return acc


def _backup_db(client: TestClient) -> bytes:
    response = client.get("/settings/backup")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return archive.read("divanarr.db")


def _restore(client: TestClient, payload: bytes):
    return client.post(
        "/settings/restore", files={"file": ("backup.zip", payload, "application/zip")},
        follow_redirects=False,
    )


def _zip(db: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("divanarr.db", db)
    return buffer.getvalue()


def test_backup_holds_no_trakt_tokens(tclient: TestClient, tmp_path: Path) -> None:
    acc = _seed(tclient)
    db = _backup_db(tclient)
    # Not even in free pages: the raw file has no trace of either token.
    assert ACCESS.encode() not in db and REFRESH.encode() not in db
    target = tmp_path / "b.db"
    target.write_bytes(db)
    conn = sqlite3.connect(target)
    row = conn.execute(
        "SELECT username, access_token, refresh_token FROM trakt_accounts WHERE id = ?", (acc,)
    ).fetchone()
    assert row == ("carol", "", "")
    assert conn.execute("SELECT COUNT(*) FROM trakt_rules").fetchone()[0] == 1
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    # The live database keeps its tokens.
    assert tclient.app.state.trakt_store.get_account(acc).tokens.access_token == ACCESS


def test_restore_tokenless_backup_keeps_data_and_needs_reconnect(tclient: TestClient) -> None:
    acc = _seed(tclient)
    payload = _zip(_backup_db(tclient))
    assert _restore(tclient, payload).status_code == 303
    store = tclient.app.state.trakt_store
    account = store.get_account(acc)
    assert account.username == "carol"
    assert account.needs_reconnect
    assert store.rules(acc) == {("movie", "tmdb:603"): True}
    assert len(store.sent_for(acc)) == 1
    # Nothing is sent to Trakt for an account without tokens.
    with respx.mock(assert_all_called=False) as router:
        router.route(host="testserver").pass_through()
        trakt = router.route(host="trakt.example.local")
        results = tclient.portal.call(tclient.app.state.trakt_syncer.run)
        assert trakt.call_count == 0
    assert results == {}


def test_restore_old_backup_with_tokens_needs_reconnect(tclient: TestClient, tmp_path: Path) -> None:
    acc = _seed(tclient)
    # An older backup, taken before tokens were stripped: a straight copy of the live file.
    old = tmp_path / "old.db"
    dest = sqlite3.connect(old)
    tclient.app.state.conn.backup(dest)
    dest.execute("PRAGMA journal_mode = DELETE")
    dest.close()
    assert ACCESS.encode() in old.read_bytes()
    assert _restore(tclient, _zip(old.read_bytes())).status_code == 303
    account = tclient.app.state.trakt_store.get_account(acc)
    assert account.needs_reconnect
    assert account.tokens.access_token == "" and account.tokens.refresh_token == ""


def test_trakt_page_shows_reconnect_for_tokenless_account(tclient: TestClient) -> None:
    acc = _seed(tclient)
    assert _restore(tclient, _zip(_backup_db(tclient))).status_code == 303
    body = tclient.get("/trakt").text
    assert "Reconnect needed" in body
    assert 'hx-post="/trakt/connect"' in body
    page = tclient.get(f"/trakt/{acc}").text
    assert "Reconnect needed" in page
    assert 'href="/trakt#device-flow"' in page or 'action="/trakt/connect"' in page


def test_trakt_page_has_no_reconnect_notice_for_connected_account(tclient: TestClient) -> None:
    _seed(tclient)
    assert "Reconnect needed" not in tclient.get("/trakt").text


def test_reconnect_restores_tokens_and_clears_notice(tclient: TestClient) -> None:
    acc = _seed(tclient)
    assert _restore(tclient, _zip(_backup_db(tclient))).status_code == 303
    store = tclient.app.state.trakt_store
    # The device flow saves the tokens for the same username on the same account.
    assert store.add_account("carol", TOKENS, baseline_at=datetime.now(UTC)) == acc
    assert not store.get_account(acc).needs_reconnect
    assert "Reconnect needed" not in tclient.get("/trakt").text
