import io
import re
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from divanarr.catalog import build_catalog
from divanarr.models import ExternalIds, SourceAccount, WatchFact

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def _account(account_id: str, source: str, username: str) -> SourceAccount:
    return SourceAccount(
        id=account_id, source=source, username=username,
        server_type="plex" if source == "plex" else "jellyfin", direct=source != "tracearr",
    )


def _movie(account: str, title: str, ids: ExternalIds) -> WatchFact:
    return WatchFact(
        account_id=account, kind="movie", title=title, year=1999, ids=ids,
        season=None, episode=None, watched_at=NOW, play_count=1, runtime_minutes=100,
        rating=None, poster=None, show_title=None,
    )


@pytest.fixture
def seeded(client: TestClient) -> TestClient:
    client.cookies.set("lang", "en")
    state = client.app.state
    state.repo.upsert_accounts(
        [
            _account("jf-alice", "jellyfin", "alice"),
            _account("plex-bob", "plex", "bob"),
            _account("tr-carol", "tracearr", "carol"),
        ],
        seen_at=NOW,
    )
    state.repo.replace_facts("jf-alice", [_movie("jf-alice", "The Matrix", ExternalIds(tmdb=1))])
    state.repo.replace_facts("plex-bob", [_movie("plex-bob", "Bob Only Film", ExternalIds(tmdb=9))])
    state.repo.replace_facts(
        "tr-carol", [_movie("tr-carol", "Mystery Film", ExternalIds())]
    )
    state.people.sync_new_accounts()
    state.catalog = build_catalog(state.repo, state.people)
    return client


def _person_id(client: TestClient, name: str) -> int:
    return next(p.id for p in client.app.state.people.list() if p.name == name)


def test_settings_page_sections_and_prefs(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    for name in ("alice", "bob", "carol"):
        assert name in body
    assert 'action="/prefs"' in body
    assert "Friends (Tracearr only)" in body
    assert 'action="/settings/backup"' not in body
    assert "/settings/backup" in body


def test_move_account_rebuilds_catalog(seeded: TestClient) -> None:
    state = seeded.app.state
    alice, bob = _person_id(seeded, "alice"), _person_id(seeded, "bob")
    titles = lambda: {i.title for i in state.catalog.history(alice)}  # noqa: E731
    assert "Bob Only Film" not in titles()
    response = seeded.post(
        "/settings/accounts/plex-bob/move", data={"person_id": str(alice)}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "Bob Only Film" in titles()
    assert bob not in {p.id for p in state.people.list()}


def test_move_account_to_new_person(seeded: TestClient) -> None:
    response = seeded.post(
        "/settings/accounts/plex-bob/move", data={"person_id": "new"}, follow_redirects=False
    )
    assert response.status_code == 303


def test_move_account_validation(seeded: TestClient) -> None:
    assert seeded.post("/settings/accounts/nope/move", data={"person_id": "new"}).status_code == 404
    assert seeded.post("/settings/accounts/plex-bob/move", data={"person_id": "999"}).status_code == 404
    assert seeded.post("/settings/accounts/plex-bob/move", data={"person_id": "x"}).status_code == 400
    assert seeded.post("/settings/accounts/plex-bob/move", data={}).status_code == 400


def test_rename_person(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    response = seeded.post(
        f"/settings/people/{alice}/rename", data={"name": "  Alicia "}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "Alicia" in {p.name for p in seeded.app.state.people.list()}


def test_rename_validation(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    assert seeded.post(f"/settings/people/{alice}/rename", data={"name": ""}).status_code == 400
    assert seeded.post(f"/settings/people/{alice}/rename", data={"name": "   "}).status_code == 400
    assert seeded.post(f"/settings/people/{alice}/rename", data={"name": "x" * 61}).status_code == 400
    assert seeded.post("/settings/people/999/rename", data={"name": "Zed"}).status_code == 404


def test_sources_section_shows_error_text(seeded: TestClient) -> None:
    repo = seeded.app.state.repo
    repo.record_run("plex", NOW, NOW, False, "boom: connection refused <b>", 0)
    repo.record_run("jellyfin", NOW, NOW, True, None, 42)
    body = seeded.get("/settings").text
    assert "boom: connection refused &lt;b&gt;" in body
    assert "42" in body


def test_diagnostics_lists_titles_without_ids(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    assert "Mystery Film" in body
    assert "carol" in body
    assert "<details" in body


def test_clear_posters(seeded: TestClient, settings) -> None:
    posters = settings.data_dir / "posters"
    posters.mkdir(exist_ok=True)
    (posters / "abc").write_bytes(b"x" * 2048)
    (posters / "abc.type").write_text("image/png")
    assert "1 file" in seeded.get("/settings").text
    response = seeded.post("/settings/posters/clear", follow_redirects=False)
    assert response.status_code == 303
    assert seeded.app.state.posters.status()["files"] == 0
    htmx = seeded.post("/settings/posters/clear", headers={"HX-Request": "true"})
    assert htmx.status_code == 204
    assert htmx.headers["HX-Refresh"] == "true"


def _backup(client: TestClient) -> bytes:
    response = client.get("/settings/backup")
    assert response.status_code == 200
    return response.content


def test_backup_is_valid_sqlite_zip(seeded: TestClient, tmp_path: Path) -> None:
    response = seeded.get("/settings/backup")
    assert response.headers["content-type"] == "application/zip"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="divanarr-backup-')
    assert disposition.endswith('.zip"')
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["divanarr.db"]
        target = tmp_path / "extracted.db"
        target.write_bytes(archive.read("divanarr.db"))
    conn = sqlite3.connect(target)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 1
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 3
    conn.close()


def _restore(client: TestClient, payload: bytes, name: str = "backup.zip"):
    return client.post(
        "/settings/restore", files={"file": (name, payload, "application/zip")},
        follow_redirects=False,
    )


def test_restore_roundtrip(seeded: TestClient) -> None:
    state = seeded.app.state
    backup = _backup(seeded)
    alice = _person_id(seeded, "alice")
    seeded.post(f"/settings/people/{alice}/rename", data={"name": "Changed"})
    assert "Changed" in {p.name for p in state.people.list()}
    response = _restore(seeded, backup)
    assert response.status_code == 303
    names = {p.name for p in state.people.list()}
    assert "alice" in names and "Changed" not in names
    assert "The Matrix" in {i.title for i in state.catalog.history(_person_id(seeded, "alice"))}
    # The app keeps working on the reconnected database.
    assert seeded.post(f"/settings/people/{_person_id(seeded, 'alice')}/rename",
                       data={"name": "Again"}).status_code in (200, 303)
    assert state.refresher._repo is state.repo
    assert not list(seeded.app.state.settings.data_dir.glob("*.tmp"))


def test_restore_v2_backup_has_empty_library(seeded: TestClient, tmp_path: Path) -> None:
    from divanarr import db as db_module

    v2 = tmp_path / "v2.db"
    conn = sqlite3.connect(v2)
    conn.executescript(
        f"BEGIN;\n{db_module._MIGRATION_1}\n{db_module._MIGRATION_2}\n"
        "PRAGMA user_version = 2;\nCOMMIT;"
    )
    conn.execute("INSERT INTO people (name) VALUES ('erin')")
    conn.commit()
    conn.close()
    response = _restore(seeded, _zip_with({"divanarr.db": v2.read_bytes()}))
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings")
    state = seeded.app.state
    assert "erin" in {p.name for p in state.people.list()}
    assert state.conn.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION
    assert state.repo.library_sources() == {}
    assert not list(state.settings.data_dir.glob("*.tmp"))


def test_restore_accepts_v1_backup(seeded: TestClient, tmp_path: Path) -> None:
    from divanarr import db as db_module

    v1 = tmp_path / "v1.db"
    conn = sqlite3.connect(v1)
    conn.executescript(f"BEGIN;\n{db_module._MIGRATION_1}\nPRAGMA user_version = 1;\nCOMMIT;")
    conn.execute("INSERT INTO people (name) VALUES ('dave')")
    conn.commit()
    conn.close()
    response = _restore(seeded, _zip_with({"divanarr.db": v1.read_bytes()}))
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings")
    state = seeded.app.state
    assert "dave" in {p.name for p in state.people.list()}
    assert state.conn.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION
    assert state.conn.execute("SELECT COUNT(*) FROM trakt_accounts").fetchone()[0] == 0
    assert not list(state.settings.data_dir.glob("*.tmp"))


def test_restore_rejects_non_zip(seeded: TestClient) -> None:
    response = _restore(seeded, b"definitely not a zip")
    assert response.status_code == 400
    assert "zip" in response.text.lower()
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def _zip_with(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_restore_rejects_bad_archives(seeded: TestClient, tmp_path: Path) -> None:
    assert _restore(seeded, _zip_with({"other.txt": b"x"})).status_code == 400
    assert _restore(seeded, _zip_with({"divanarr.db": b"not sqlite at all"})).status_code == 400
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert _restore(seeded, _zip_with({"divanarr.db": empty.read_bytes()})).status_code == 400
    assert _restore(seeded, _zip_with({"../divanarr.db": b"x"})).status_code == 400
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_restore_rejects_oversized_upload(seeded: TestClient, monkeypatch) -> None:
    from divanarr.web import routes_settings

    monkeypatch.setattr(routes_settings, "MAX_UPLOAD_BYTES", 1024)
    response = _restore(seeded, b"0" * 4096)
    assert response.status_code == 400
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_restore_error_is_shown_on_page(seeded: TestClient) -> None:
    response = _restore(seeded, b"nope")
    assert response.status_code == 400
    assert 'role="alert"' in response.text
    assert "Settings" in response.text


def _post_restore_chunked(client: TestClient):
    return client.post(
        "/settings/restore",
        content=iter([b"--x\r\n", b"--x--\r\n"]),
        headers={"content-type": "multipart/form-data; boundary=x"},
    )


def test_restore_requires_content_length(seeded: TestClient) -> None:
    assert _post_restore_chunked(seeded).status_code == 411
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_restore_rejects_oversized_content_length_before_reading(
    seeded: TestClient, monkeypatch
) -> None:
    from starlette.requests import Request

    from divanarr.web import routes_settings

    async def _boom(self, *args, **kwargs):
        raise AssertionError("body must not be parsed")

    monkeypatch.setattr(routes_settings, "MAX_UPLOAD_BYTES", 1024)
    monkeypatch.setattr(Request, "form", _boom)
    response = _restore(seeded, b"0" * 300_000)
    assert response.status_code == 400
    assert "200 MB" in response.text
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_restore_failure_after_replace_rolls_back(seeded: TestClient, monkeypatch) -> None:
    from divanarr.web import routes_settings

    backup = _backup(seeded)
    data_dir = seeded.app.state.settings.data_dir
    real = routes_settings.migrate
    calls = {"n": 0}

    def flaky(conn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("migrate exploded")
        real(conn)

    monkeypatch.setattr(routes_settings, "migrate", flaky)
    response = _restore(seeded, backup)
    assert response.status_code == 400
    assert "previous data was kept" in response.text
    page = seeded.get("/settings")
    assert page.status_code == 200
    assert "alice" in page.text and "bob" in page.text
    assert "alice" in {p.name for p in seeded.app.state.people.list()}
    assert not (data_dir / "divanarr.db.prev").exists()
    assert not list(data_dir.glob("*.tmp"))


def _db_with(tmp_path: Path, sql: str, migrate_first: bool = True) -> bytes:
    from divanarr.db import connect, migrate

    path = tmp_path / "crafted.db"
    path.unlink(missing_ok=True)
    conn = connect(path)
    if migrate_first:
        migrate(conn)
    conn.executescript(sql)
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    return path.read_bytes()


def test_restore_rejects_trigger_view_and_wrong_columns(seeded: TestClient, tmp_path: Path) -> None:
    trigger = _db_with(
        tmp_path,
        "CREATE TRIGGER t AFTER INSERT ON kv BEGIN DELETE FROM people; END;",
    )
    view = _db_with(tmp_path, "CREATE VIEW v AS SELECT 1;")
    extra_column = _db_with(tmp_path, "ALTER TABLE people ADD COLUMN extra TEXT;")
    for payload in (trigger, view, extra_column):
        assert _restore(seeded, _zip_with({"divanarr.db": payload})).status_code == 400
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_validate_database_handles_special_characters_in_path(tmp_path: Path) -> None:
    from divanarr.web import routes_settings

    folder = tmp_path / "data#dir?x"
    folder.mkdir()
    (folder / "ok.db").write_bytes(_db_with(tmp_path, ""))
    routes_settings._validate_database(folder / "ok.db")


def _fail_first_call(monkeypatch, name: str, times: int = 1):
    from divanarr.web import routes_settings

    real = getattr(routes_settings, name)
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= times:
            raise RuntimeError(f"{name} exploded")
        return real(*args, **kwargs)

    monkeypatch.setattr(routes_settings, name, flaky)


def test_rollback_replace_failure_keeps_prev(seeded: TestClient, monkeypatch) -> None:
    from divanarr.web import routes_settings

    backup = _backup(seeded)
    data_dir = seeded.app.state.settings.data_dir
    real_replace = routes_settings.os.replace
    calls = {"n": 0}

    def replace(src, dst):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError("replace refused")
        return real_replace(src, dst)

    _fail_first_call(monkeypatch, "migrate")
    monkeypatch.setattr(routes_settings.os, "replace", replace)
    response = _restore(seeded, backup)
    assert response.status_code == 400
    assert "divanarr.db.prev" in response.text
    assert (data_dir / "divanarr.db.prev").exists()
    monkeypatch.undo()


def test_rollback_reopen_failure_is_reported(seeded: TestClient, monkeypatch) -> None:
    backup = _backup(seeded)
    data_dir = seeded.app.state.settings.data_dir
    _fail_first_call(monkeypatch, "migrate", times=2)
    response = _restore(seeded, backup)
    assert response.status_code == 400
    assert "divanarr.db.prev" in response.text
    live = sqlite3.connect(data_dir / "divanarr.db")
    assert live.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 3
    live.close()
    monkeypatch.undo()


def test_prev_copy_failure_aborts_before_replace(seeded: TestClient, monkeypatch) -> None:
    from divanarr.web import routes_settings

    backup = _backup(seeded)
    data_dir = seeded.app.state.settings.data_dir

    def refuse(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(routes_settings.os, "link", refuse)
    monkeypatch.setattr(routes_settings.shutil, "copy2", refuse)
    ident = (data_dir / "divanarr.db").stat().st_ino
    response = _restore(seeded, backup)
    assert response.status_code == 400
    assert "previous data was kept" in response.text
    assert not list(data_dir.glob("divanarr.db.prev*"))
    assert (data_dir / "divanarr.db").stat().st_ino == ident
    assert "alice" in seeded.get("/settings").text
    monkeypatch.undo()


def test_failure_before_replace_never_touches_live_file(seeded: TestClient, monkeypatch) -> None:
    backup = _backup(seeded)
    data_dir = seeded.app.state.settings.data_dir
    _fail_first_call(monkeypatch, "_fsync_path")
    response = _restore(seeded, backup)
    assert response.status_code == 400
    assert not (data_dir / "divanarr.db.prev").exists()
    assert "alice" in {p.name for p in seeded.app.state.people.list()}
    monkeypatch.undo()


def test_settings_grid_does_not_overflow_on_narrow_screens(seeded: TestClient) -> None:
    assert "grid-cols-1 gap-4 lg:grid-cols-2" in seeded.get("/settings").text


def test_tracearr_seasons_run_uses_season_label(seeded: TestClient) -> None:
    repo = seeded.app.state.repo
    repo.record_run("tracearr-seasons", NOW, NOW, True, None, 7)
    body = seeded.get("/settings").text
    assert "7 seasons" in body
    assert "7 watched items" not in body
    seeded.cookies.set("lang", "it")
    assert "7 stagioni" in seeded.get("/settings").text


def test_tracearr_plays_run_does_not_break_settings(seeded: TestClient) -> None:
    repo = seeded.app.state.repo
    repo.record_run("tracearr-plays", NOW, NOW, True, None, 3)
    repo.record_run("tracearr-plays", NOW, NOW, False, "history boom", 0)
    response = seeded.get("/settings")
    assert response.status_code == 200
    assert "tracearr-plays" in response.text
    assert "history boom" in response.text


def test_move_select_has_disabled_placeholder(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    assert '<option value="" disabled selected>Move to…</option>' in body
    seeded.cookies.set("lang", "it")
    assert "Sposta in…" in seeded.get("/settings").text
    assert seeded.post("/settings/accounts/plex-bob/move", data={"person_id": ""}).status_code == 400


def test_backup_waits_for_the_repo_lock(seeded: TestClient) -> None:
    import threading

    from divanarr.web import routes_settings

    state = seeded.app.state
    holding, release = threading.Event(), threading.Event()
    done = threading.Event()

    def holder():
        with state.repo.lock:
            holding.set()
            release.wait(timeout=5)

    def backup():
        routes_settings._backup_bytes(state.conn, state.repo.lock)
        done.set()

    threads = [threading.Thread(target=holder), threading.Thread(target=backup)]
    threads[0].start()
    holding.wait(timeout=5)
    threads[1].start()
    assert not done.wait(timeout=0.2)
    release.set()
    assert done.wait(timeout=5)
    for thread in threads:
        thread.join(timeout=5)


def test_restore_checkpoints_wal_and_keeps_the_shared_lock(seeded: TestClient) -> None:
    state = seeded.app.state
    backup = _backup(seeded)
    old_lock = state.repo.lock
    statements: list[str] = []
    state.conn.set_trace_callback(statements.append)
    assert _restore(seeded, backup).status_code == 303
    assert "PRAGMA wal_checkpoint(TRUNCATE)" in statements
    assert state.repo.lock is old_lock


def test_restore_keeps_an_existing_prev_file(seeded: TestClient) -> None:
    data_dir = seeded.app.state.settings.data_dir
    leftover = data_dir / "divanarr.db.prev"
    leftover.write_bytes(b"left by an earlier failed restore")
    assert _restore(seeded, _backup(seeded)).status_code == 303
    kept = list(data_dir.glob("divanarr.db.prev-*"))
    assert len(kept) == 1
    assert kept[0].read_bytes() == b"left by an earlier failed restore"
    assert not leftover.exists()


def test_restore_rejects_crafted_monitored_value(seeded: TestClient, tmp_path: Path) -> None:
    for value in ("5", "[[1]]", "not json"):
        payload = _db_with(
            tmp_path,
            f"INSERT INTO kv (key, value) VALUES ('watched_by_all.people', '{value}');",
        )
        response = _restore(seeded, _zip_with({"divanarr.db": payload}))
        assert response.status_code == 400, value
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def test_restore_rejects_malformed_library_ids(seeded: TestClient, tmp_path: Path) -> None:
    for value in ("not json", "[1]"):
        payload = _db_with(
            tmp_path,
            "INSERT INTO library_items (source, kind, ids, season, episode) "
            f"VALUES ('jellyfin', 'movie', '{value}', NULL, NULL);",
        )
        response = _restore(seeded, _zip_with({"divanarr.db": payload}))
        assert response.status_code == 400, value
        assert "is not a healthy SQLite database" in response.text
    assert "alice" in {p.name for p in seeded.app.state.people.list()}


def _v1_file(path: Path, extra: str = "") -> Path:
    from divanarr import db as db_module

    conn = sqlite3.connect(path)
    conn.executescript(f"BEGIN;\n{db_module._MIGRATION_1}\nPRAGMA user_version = 1;\nCOMMIT;")
    if extra:
        conn.executescript(extra)
    conn.close()
    return path


def _no_leftovers(directory: Path) -> None:
    names = [p.name for p in directory.iterdir()]
    assert not [n for n in names if n.startswith(".restore-migrate-")], names
    assert not [n for n in names if n.endswith(("-wal", "-shm"))], names


def test_upgrade_database_migrates_v1_staged_file(tmp_path: Path) -> None:
    from divanarr.web import routes_settings

    staged = _v1_file(tmp_path / "staged.db")
    routes_settings._upgrade_database(staged)
    conn = sqlite3.connect(staged)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == routes_settings.SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM trakt_accounts").fetchone()[0] == 0
    conn.close()
    routes_settings._validate_database(staged)
    _no_leftovers(tmp_path)


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        ("CREATE TRIGGER t AFTER INSERT ON people BEGIN SELECT 1; END;",
         "settings.error.version"),
        ("CREATE VIEW v AS SELECT * FROM people;", "settings.error.version"),
        ("DROP TABLE seasons;", "settings.error.version"),
        ("CREATE TABLE trakt_accounts (x INTEGER);", "settings.error.sqlite"),
    ],
)
def test_upgrade_database_rejects_bad_v1_files(tmp_path: Path, extra: str, key: str) -> None:
    from divanarr.web import routes_settings

    staged = _v1_file(tmp_path / "staged.db", extra)
    with pytest.raises(routes_settings.RestoreError) as caught:
        routes_settings._upgrade_database(staged)
    assert caught.value.key == key
    _no_leftovers(tmp_path)


def test_upgrade_database_maps_oserror_and_cleans_up(tmp_path: Path, monkeypatch) -> None:
    from divanarr.web import routes_settings

    staged = _v1_file(tmp_path / "staged.db")

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(routes_settings.shutil, "copyfile", _boom)
    with pytest.raises(routes_settings.RestoreError) as caught:
        routes_settings._upgrade_database(staged)
    assert caught.value.key == "settings.error.io"
    _no_leftovers(tmp_path)


def test_settings_shows_inventory_counts(seeded: TestClient) -> None:
    from divanarr.library import LibraryItem

    class _Src:
        def __init__(self, name: str) -> None:
            self.name = name

        async def library(self):
            return []

    state = seeded.app.state
    state.sources[:] = [_Src("jellyfin"), _Src("plex")]
    state.repo.record_run("jellyfin", NOW, NOW, True, 1, None)
    state.repo.record_run("plex", NOW, NOW, True, 1, None)
    state.repo.replace_library(
        "jellyfin", [LibraryItem("movie", ExternalIds(tmdb=n)) for n in range(1, 2341)], NOW
    )
    body = seeded.get("/settings").text
    assert "2,340 items in library" in body
    assert "Library not read yet" in body
    assert "Titles no longer on your media servers. Trakt still receives every view." in body
    seeded.cookies.set("lang", "it")
    body = seeded.get("/settings").text
    assert "2.340 elementi in libreria" in body
    assert "Titoli non più presenti sui tuoi server. Trakt riceve comunque ogni visione." in body


def test_settings_has_kicker(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    assert re.search(r"</h1>\s*<p class=\"kicker[^\"]*\">", body)


def test_settings_prefs_are_segmented_without_menu_items(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    assert "menu-item" not in body
    assert body.count('class="segmented') >= 2
    assert re.search(r'name="theme" value="dark"[^>]*>', body)
    assert body.count('aria-pressed="true"') >= 2  # current theme, current language


def test_no_oversized_radii_in_templates() -> None:
    root = Path(__file__).resolve().parents[2] / "divanarr" / "web" / "templates"
    for path in root.rglob("*.html"):
        text = path.read_text()
        assert "rounded-2xl" not in text and "rounded-xl" not in text, path


def test_settings_language_buttons_have_accessible_names(seeded: TestClient) -> None:
    # The visible text is the accessible name (no aria-label to mismatch it).
    for ui_lang in ("en", "it"):
        seeded.cookies.set("lang", ui_lang)
        body = seeded.get("/settings").text
        for code, name in (("en", "English"), ("it", "Italiano")):
            button = re.search(
                rf'<button[^>]*name="lang" value="{code}" lang="{code}" class="segment"[^>]*>(.*?)</button>',
                body, re.S,
            )
            assert button, (ui_lang, code)
            assert "aria-label" not in button.group(0)
            assert re.search(r"aria-pressed=\"(true|false)\"", button.group(0))
            assert re.sub(r"<[^>]+>", "", button.group(1)).strip() == name


def test_maintenance_actions_sit_beside_their_text(client: TestClient) -> None:
    body = client.get("/settings").text
    assert body.count('class="maint-row') == 2
    posters = body[body.index('class="maint-row'):body.index('action="/settings/posters/clear"')]
    assert "settings.maint" not in posters  # strings rendered, not keys
    backup = body[body.index('class="maint-row mt-5'):]
    assert backup.index('href="/settings/backup"') < backup.index("</section>")


def test_restore_hides_url_errors_in_a_current_schema_backup(seeded: TestClient, tmp_path: Path) -> None:
    from divanarr import db as db_module

    path = tmp_path / "crafted.db"
    conn = sqlite3.connect(path)
    db_module.migrate(conn)
    conn.execute(
        "INSERT INTO refresh_runs (source, started_at, finished_at, ok, error, facts) "
        "VALUES ('plex', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', 0, "
        "'failed for http://192.0.2.5:32400/library', 0)"
    )
    conn.commit()
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    assert _restore(seeded, _zip_with({"divanarr.db": path.read_bytes()})).status_code == 303
    row = seeded.app.state.conn.execute(
        "SELECT error FROM refresh_runs WHERE source = 'plex'"
    ).fetchone()
    assert row[0] == "code:hidden"
    assert "192.0.2.5" not in seeded.get("/settings").text


def test_source_errors_render_as_friendly_text(seeded: TestClient) -> None:
    repo = seeded.app.state.repo
    from datetime import UTC, datetime

    when = datetime(2026, 12, 13, tzinfo=UTC)
    repo.record_run("plex", when, when, False, "code:unreachable", 0)
    repo.record_run("jellyfin", when, when, False, "code:http:401", 0)
    seeded.cookies.set("lang", "en")
    page = seeded.get("/settings").text
    assert "unreachable" in page and "HTTP 401 response" in page
    assert "code:unreachable" not in page and "code:http" not in page
    seeded.cookies.set("lang", "it")
    page = seeded.get("/").text
    assert "non raggiungibile" in page and "risposta HTTP 401" in page
