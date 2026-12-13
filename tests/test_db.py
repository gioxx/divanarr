from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from divanarr import db as db_module
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact


@pytest.fixture
def conn(tmp_path: Path):
    connection = connect(tmp_path / "test.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn) -> Repo:
    return Repo(conn)


NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def _account(account_id: str, source: str = "jellyfin", username: str = "alice") -> SourceAccount:
    return SourceAccount(
        id=account_id,
        source=source,
        username=username,
        server_type="jellyfin" if source != "plex" else "plex",
        direct=source != "tracearr",
    )


def _fact(account_id: str, title: str, watched_at: datetime | None = NOW) -> WatchFact:
    return WatchFact(
        account_id=account_id,
        kind="movie",
        title=title,
        year=2020,
        ids=ExternalIds(tmdb=603, imdb="tt0133093", tvdb=None),
        season=None,
        episode=None,
        watched_at=watched_at,
        play_count=2,
        runtime_minutes=136,
        rating=8.7,
        poster="/posters/abc.jpg",
        show_title=None,
    )


def test_migrate_is_idempotent(conn):
    migrate(conn)
    migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION


def test_connect_sets_pragmas(tmp_path: Path):
    connection = connect(tmp_path / "pragmas.db")
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.row_factory is not None
    finally:
        connection.close()


def test_replace_facts_roundtrip(repo):
    repo.upsert_accounts([_account("acc-a")], seen_at=NOW)
    cet = timezone(timedelta(hours=1))
    facts = [
        _fact("acc-a", "Heat", watched_at=NOW),
        _fact("acc-a", "Ronin", watched_at=datetime(2026, 12, 11, 21, 30, tzinfo=cet)),
    ]
    repo.replace_facts("acc-a", facts)

    loaded = repo.all_facts()
    assert loaded == facts
    assert loaded[1].watched_at.utcoffset() == timedelta(0)
    assert loaded[0].ids == ExternalIds(tmdb=603, imdb="tt0133093", tvdb=None)


def test_replace_facts_replaces_only_that_account(repo):
    repo.upsert_accounts([_account("acc-a"), _account("acc-b", username="bob")], seen_at=NOW)
    repo.replace_facts("acc-a", [_fact("acc-a", "Heat")])
    repo.replace_facts("acc-b", [_fact("acc-b", "Ronin")])

    repo.replace_facts("acc-a", [_fact("acc-a", "Alien")])

    titles = sorted((f.account_id, f.title) for f in repo.all_facts())
    assert titles == [("acc-a", "Alien"), ("acc-b", "Ronin")]


def test_replace_facts_rejects_naive_datetime(repo):
    repo.upsert_accounts([_account("acc-a")], seen_at=NOW)
    repo.replace_facts("acc-a", [_fact("acc-a", "Heat")])

    with pytest.raises(ValueError):
        repo.replace_facts("acc-a", [_fact("acc-a", "Ronin", watched_at=datetime(2026, 1, 1))])
    # the failed call rolled back: the previous facts are still there
    assert [f.title for f in repo.all_facts()] == ["Heat"]


def test_kv_roundtrip_json(repo):
    repo.kv_set("ranking", [1, 2])
    assert repo.kv_get("ranking", None) == [1, 2]
    assert repo.kv_get("missing", {"fallback": True}) == {"fallback": True}


def test_seasons_roundtrip_per_source(repo):
    show_ids = ExternalIds(tmdb=1399, imdb=None, tvdb=121361)
    jelly = [SeasonInfo(show_ids, "Game of Thrones", 1, 10, "jellyfin", None)]
    plex = [SeasonInfo(show_ids, "Game of Thrones", 2, 10, "plex", "/posters/got.jpg")]
    repo.replace_seasons("jellyfin", jelly)
    repo.replace_seasons("plex", plex)
    repo.replace_seasons("jellyfin", [])

    assert repo.all_seasons() == plex


def test_last_runs_returns_latest_per_source(repo):
    t0 = NOW
    repo.record_run("jellyfin", t0, t0 + timedelta(seconds=5), True, None, 10)
    repo.record_run("jellyfin", t0 + timedelta(hours=1), t0 + timedelta(hours=1, seconds=3), False, "boom", 0)
    repo.record_run("plex", t0, t0 + timedelta(seconds=2), True, None, 4)

    runs = repo.last_runs()
    assert set(runs) == {"jellyfin", "plex"}
    assert runs["jellyfin"] == {
        "started_at": t0 + timedelta(hours=1),
        "finished_at": t0 + timedelta(hours=1, seconds=3),
        "ok": False,
        "error": "boom",
        "facts": 0,
    }
    assert runs["plex"]["ok"] is True
    assert runs["plex"]["facts"] == 4


def test_last_success_at_ignores_failed_runs(repo):
    assert repo.last_success_at() is None
    repo.record_run("jellyfin", NOW, NOW + timedelta(seconds=5), True, None, 1)
    repo.record_run("plex", NOW, NOW + timedelta(minutes=9), False, "down", 0)
    assert repo.last_success_at() == NOW + timedelta(seconds=5)


def test_record_run_rejects_naive_datetime(repo):
    with pytest.raises(ValueError):
        repo.record_run("jellyfin", datetime(2026, 1, 1), NOW, True, None, 0)


def test_upsert_accounts_updates_existing_rows(repo):
    repo.upsert_accounts([_account("acc-a", username="alice")], seen_at=NOW)
    later = NOW + timedelta(days=1)
    repo.upsert_accounts([_account("acc-a", username="alice2")], seen_at=later)

    accounts = repo.list_accounts()
    assert accounts == [
        SourceAccount(
            id="acc-a", source="jellyfin", username="alice2", server_type="jellyfin", direct=True
        )
    ]


def test_deleting_account_cascades_facts(repo, conn):
    repo.upsert_accounts([_account("acc-a")], seen_at=NOW)
    repo.replace_facts("acc-a", [_fact("acc-a", "Heat")])

    with conn:
        conn.execute("DELETE FROM accounts WHERE id = ?", ("acc-a",))

    assert repo.all_facts() == []


def test_create_and_list_people(repo):
    first = repo.create_person("alice")
    second = repo.create_person("bob")
    assert first != second
    assert repo.list_people() == [(first, "alice"), (second, "bob")]


def test_assign_account_maps_and_reassigns(repo):
    repo.upsert_accounts([_account("acc-a")], seen_at=NOW)
    first = repo.create_person("alice")
    second = repo.create_person("alice work")

    repo.assign_account("acc-a", first)
    assert repo.person_accounts() == {"acc-a": first}

    repo.assign_account("acc-a", second)
    assert repo.person_accounts() == {"acc-a": second}


def test_rename_person(repo):
    person = repo.create_person("alice")
    assert repo.rename_person(person, "Alice") is True
    assert repo.list_people() == [(person, "Alice")]
    assert repo.rename_person(person + 100, "Nobody") is False


def test_delete_person_cascades_assignments_only(repo, conn):
    repo.upsert_accounts([_account("acc-a")], seen_at=NOW)
    person = repo.create_person("alice")
    repo.assign_account("acc-a", person)

    repo.delete_person(person)

    assert repo.list_people() == []
    assert repo.person_accounts() == {}
    assert [a.id for a in repo.list_accounts()] == ["acc-a"]


TRAKT_TABLES = {
    "trakt_accounts", "trakt_rules", "trakt_sent", "trakt_sent_tokens", "trakt_runs",
    "tracearr_plays",
}


def test_migration_2_creates_trakt_tables(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TRAKT_TABLES <= names
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION


def test_migration_2_on_v1_db_keeps_data(tmp_path: Path):
    c = connect(tmp_path / "v1.db")
    c.executescript(f"BEGIN;\n{db_module._MIGRATION_1}\nPRAGMA user_version = 1;\nCOMMIT;")
    c.execute("INSERT INTO accounts VALUES ('a1', 'jellyfin', 'alice', 'jellyfin', 1, NULL)")
    c.execute("INSERT INTO people (name) VALUES ('alice')")
    c.commit()
    migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION
    assert c.execute("SELECT username FROM accounts").fetchone()[0] == "alice"
    assert c.execute("SELECT name FROM people").fetchone()[0] == "alice"
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TRAKT_TABLES <= names
    c.close()


def test_shared_helpers_are_public():
    from datetime import UTC, datetime

    from divanarr.db import parse_utc, utc_iso
    from divanarr.models import valid_imdb, valid_positive_int
    from divanarr.trakt.planner import INITIAL_DEFAULTS, send_allowed

    when = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    assert parse_utc(utc_iso(when)) == when
    assert valid_imdb("tt0000001") == "tt0000001" and valid_positive_int(-1) is None
    assert send_allowed("movie", frozenset(), {}, INITIAL_DEFAULTS) is True


def test_no_private_helpers_cross_modules():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "divanarr"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(?:repo|_repo)\._conn\b", text), path
        assert not re.search(r"\bdb_module\._|from divanarr\.db import [^\n]*\b_", text), path
        if path.name == "routes_trakt.py":
            assert '"tracearr:"' not in text, "use TRACEARR_PREFIX"


def test_migration_4_adds_account_defaults_to_existing_rows(tmp_path: Path):
    c = connect(tmp_path / "v3.db")
    for version, script in enumerate(
        [db_module._MIGRATION_1, db_module._MIGRATION_2, db_module._MIGRATION_3], start=1
    ):
        c.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    c.execute(
        "INSERT INTO trakt_accounts (username, access_token, refresh_token, expires_at, "
        "baseline_at) VALUES ('carol', 'a', 'r', '2026-12-12T10:00:00+00:00', "
        "'2026-12-01T00:00:00+00:00')"
    )
    c.commit()
    migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION
    row = c.execute("SELECT default_movie_send, default_show_send FROM trakt_accounts").fetchone()
    assert (row[0], row[1]) == (1, 0)
    c.close()


def test_migration_5_adds_links_table(conn):
    columns = {r[1] for r in conn.execute("PRAGMA table_info(links)")}
    assert columns == {"id", "name", "url", "icon", "position"}
    assert db_module.SCHEMA_VERSION == 5
