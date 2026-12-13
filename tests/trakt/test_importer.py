import io
import json
import sqlite3
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dataclasses import replace

import httpx

from divanarr.config import Settings
from divanarr.db import Repo, connect, migrate
from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.importer import ImportSummary, TraktImportError, import_old_backup
from divanarr.trakt.planner import INITIAL_DEFAULTS, plan_account
from divanarr.trakt.client import Tokens, TraktClient
from divanarr.trakt.store import SOURCE_PEOPLE_KEY, TokenKeeper, TraktStore
from divanarr.trakt.sync import TraktSyncer

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
LAST = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)  # the old app's sync point
BEFORE = datetime(2026, 10, 1, 20, 0, tzinfo=UTC)
AFTER = datetime(2026, 11, 20, 20, 0, tzinfo=UTC)
EXPIRES = datetime(2027, 1, 10, 8, 0, tzinfo=UTC)

SERIES_ID = "a1" * 16
MOVIE_ID = "b2" * 16
MISSING_ID = "c3" * 16


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "import.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


@pytest.fixture
def store(repo: Repo) -> TraktStore:
    return TraktStore(repo)


@pytest.fixture
def people(repo: Repo) -> PeopleService:
    repo.upsert_accounts(
        [
            SourceAccount("jellyfin:u-alice", "jellyfin", "alice", "jellyfin", True),
            SourceAccount("plex:alice", "plex", "alice", "plex", True),
            SourceAccount("jellyfin:u-bob", "jellyfin", "bob", "jellyfin", True),
            SourceAccount("jellyfin:u-carol", "jellyfin", "carol", "jellyfin", False),
        ],
        NOW,
    )
    service = PeopleService(repo)
    service.sync_new_accounts()
    repo.record_run("jellyfin", NOW, NOW, True, None, 0)  # imports need a refresh first
    return service


class FakeJellyfin:
    def __init__(self, items: dict[str, tuple[str, ExternalIds, str]]) -> None:
        self.items = items
        self.calls: list[list[str]] = []

    async def items_by_id(self, ids: list[str]) -> dict[str, tuple[str, ExternalIds, str]]:
        self.calls.append(list(ids))
        return {i: self.items[i] for i in ids if i in self.items}


def jellyfin_items() -> FakeJellyfin:
    return FakeJellyfin(
        {
            SERIES_ID: ("series", ExternalIds(tvdb=121361), "Invented Show"),
            MOVIE_ID: ("movie", ExternalIds(tmdb=27205), "Invented Movie"),
        }
    )


def old_db(path: Path, settings: list[tuple], items: list[tuple]) -> bytes:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")  # the old app's mode
    conn.execute(
        "CREATE TABLE account_settings (username TEXT PRIMARY KEY, "
        "enabled INTEGER NOT NULL DEFAULT 0, last_synced REAL NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE account_items (username TEXT NOT NULL, item_key TEXT NOT NULL, "
        "enabled INTEGER NOT NULL, PRIMARY KEY (username, item_key))"
    )
    conn.executemany("INSERT INTO account_settings VALUES (?, ?, ?)", settings)
    conn.executemany("INSERT INTO account_items VALUES (?, ?, ?)", items)
    conn.commit()
    conn.close()
    return path.read_bytes()


def old_zip(
    tmp_path: Path,
    *,
    accounts: list[dict] | None = None,
    last_synced: dict | None = None,
    settings: list[tuple] | None = None,
    items: list[tuple] | None = None,
    jellyfin_state: dict | None = None,
    with_db: bool = True,
) -> bytes:
    if accounts is None:
        accounts = [
            {
                "username": "trakt-alice",
                "access_token": "access-alice",
                "refresh_token": "refresh-alice",
                "expires_at": EXPIRES.timestamp(),
            },
            {
                "username": "trakt-bob",
                "access_token": "access-bob",
                "refresh_token": "refresh-bob",
                "expires_at": EXPIRES.timestamp(),
            },
        ]
    if last_synced is None:
        last_synced = {"trakt-alice": LAST.timestamp()}
    if settings is None:
        settings = [("trakt-alice", 1, LAST.timestamp()), ("trakt-bob", 0, 0.0)]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps({"timestamp": 0, "files": []}))
        archive.writestr(
            "trakt_accounts.json", json.dumps({"accounts": accounts, "last_synced": last_synced})
        )
        if with_db:
            db_path = tmp_path / f"old-{len(list(tmp_path.iterdir()))}.db"
            archive.writestr("trakt_sync.db", old_db(db_path, settings, items or []))
        if jellyfin_state is not None:
            archive.writestr("jellyfin_state.json", json.dumps(jellyfin_state))
    return buffer.getvalue()


def movie(acct, tmdb, watched_at, count=1) -> WatchFact:
    return WatchFact(
        account_id=acct, kind="movie", title=f"Movie {tmdb}", year=2020,
        ids=ExternalIds(tmdb=tmdb), season=None, episode=None, watched_at=watched_at,
        play_count=count, runtime_minutes=None, rating=None, poster=None, show_title=None,
    )


def episode(acct, tvdb, season, ep, watched_at) -> WatchFact:
    return WatchFact(
        account_id=acct, kind="episode", title=f"Episode {ep}", year=None,
        ids=ExternalIds(tvdb=tvdb), season=season, episode=ep, watched_at=watched_at,
        play_count=1, runtime_minutes=None, rating=None, poster=None, show_title="Invented Show",
    )


def ledger(repo: Repo) -> list[dict]:
    rows = repo._conn.execute("SELECT * FROM trakt_sent ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def by_name(store: TraktStore) -> dict:
    return {a.username: a for a in store.list_accounts()}


async def run(zip_bytes, store, repo, people, jellyfin=None) -> ImportSummary:
    return await import_old_backup(zip_bytes, store, repo, people, jellyfin, NOW)


async def test_imports_accounts_tokens_and_baseline(tmp_path, repo, store, people):
    summary = await run(old_zip(tmp_path), store, repo, people, jellyfin_items())

    assert summary.accounts == ["trakt-alice", "trakt-bob"]
    accounts = by_name(store)
    alice, bob = accounts["trakt-alice"], accounts["trakt-bob"]
    assert alice.tokens.access_token == "access-alice"
    assert alice.tokens.refresh_token == "refresh-alice"
    assert alice.tokens.expires_at == EXPIRES
    assert alice.baseline_at == LAST
    assert alice.enabled is True
    assert alice.backlog_state == "pending"
    # No sync point: the baseline is the import time, and nothing is seeded.
    assert bob.baseline_at == NOW
    assert bob.enabled is False
    assert bob.backlog_state == "pending"
    assert summary.seeded == {"trakt-alice": 0, "trakt-bob": 0}
    # The old app has no per-account defaults: imported accounts keep the initial ones.
    assert alice.defaults == bob.defaults == INITIAL_DEFAULTS


async def test_enabled_defaults_to_true_and_json_sync_point_without_db(
    tmp_path, repo, store, people
):
    summary = await run(old_zip(tmp_path, with_db=False), store, repo, people)

    accounts = by_name(store)
    assert accounts["trakt-alice"].enabled is True
    assert accounts["trakt-bob"].enabled is True
    assert accounts["trakt-alice"].baseline_at == LAST
    assert summary.rules_mapped == 0


async def test_maps_provider_rules_and_jellyfin_series_rules(tmp_path, repo, store, people):
    items = [
        ("trakt-alice", "tmdb:603", 1),
        ("trakt-alice", "imdb:tt0133093", 0),
        ("trakt-alice", "tvdb:81189", 1),
        ("trakt-alice", SERIES_ID, 1),
        ("trakt-bob", MOVIE_ID, 0),
    ]
    jellyfin = jellyfin_items()
    summary = await run(old_zip(tmp_path, items=items), store, repo, people, jellyfin)

    accounts = by_name(store)
    assert store.rules(accounts["trakt-alice"].id) == {
        ("movie", "movie|tmdb:603"): True,
        ("movie", "movie|imdb:tt0133093"): False,
        ("movie", "movie|tvdb:81189"): True,
        ("show", "show|tvdb:121361"): True,
    }
    assert store.rules(accounts["trakt-bob"].id) == {("movie", "movie|tmdb:27205"): False}
    assert summary.rules_mapped == 5
    assert summary.rules_unmapped == []
    assert sorted(jellyfin.calls[0]) == sorted([SERIES_ID, MOVIE_ID])


async def test_unmapped_rules_are_reported_not_fatal(tmp_path, repo, store, people):
    items = [
        ("trakt-alice", "tmdb:603", 1),
        ("trakt-alice", MISSING_ID, 1),
        ("trakt-alice", "tmdb:not-a-number", 1),
        ("trakt-alice", "weird-key", 0),
        ("trakt-ghost", "tmdb:604", 1),  # no such account in the backup
    ]
    summary = await run(old_zip(tmp_path, items=items), store, repo, people, jellyfin_items())

    assert summary.rules_mapped == 1
    assert summary.rules_unmapped == sorted([MISSING_ID, "tmdb:not-a-number", "weird-key"])
    assert ("trakt.import.warning.ignored_rules", {"name": "trakt-ghost"}) in summary.warnings
    assert by_name(store).keys() == {"trakt-alice", "trakt-bob"}


async def test_jellyfin_keys_unmapped_without_jellyfin(tmp_path, repo, store, people):
    items = [("trakt-alice", SERIES_ID, 1), ("trakt-alice", "tmdb:603", 1)]
    summary = await run(old_zip(tmp_path, items=items), store, repo, people, None)

    assert summary.rules_mapped == 1
    assert summary.rules_unmapped == [SERIES_ID]
    assert ("trakt.import.warning.no_jellyfin", {}) in summary.warnings


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"selected_users": ["u-bob"], "initialized": True}, ["bob"]),
        ({"selected_users": ["u-bob"], "initialized": False}, []),
        (None, []),
    ],
)
async def test_selected_users_become_source_people(
    tmp_path, repo, store, people, state, expected
):
    repo.kv_set(SOURCE_PEOPLE_KEY, [p.id for p in people.list() if p.name == "carol"])
    summary = await run(old_zip(tmp_path, jellyfin_state=state), store, repo, people)

    names = {p.id: p.name for p in people.list()}
    assert summary.source_people == expected
    assert [names[pid] for pid in repo.kv_get(SOURCE_PEOPLE_KEY, None)] == expected
    if not expected:  # an empty selection means every household person
        assert sorted(names[pid] for pid in store.source_people()) == ["alice", "bob"]


async def test_seeds_ledger_only_up_to_last_synced_for_jellyfin_facts(
    tmp_path, repo, store, people
):
    repo.replace_facts(
        "jellyfin:u-alice",
        [
            movie("jellyfin:u-alice", 101, BEFORE, count=2),  # seeded
            movie("jellyfin:u-alice", 102, AFTER),  # after the sync point
            movie("jellyfin:u-alice", 103, BEFORE),  # blocked by a rule
            episode("jellyfin:u-alice", 121361, 1, 1, BEFORE),  # show enabled: seeded
            episode("jellyfin:u-alice", 999, 1, 1, BEFORE),  # show without rule: never sent
        ],
    )
    repo.replace_facts("plex:alice", [movie("plex:alice", 104, BEFORE)])  # not a Jellyfin fact
    repo.replace_facts("jellyfin:u-carol", [movie("jellyfin:u-carol", 105, BEFORE)])  # not a source
    items = [("trakt-alice", "tmdb:103", 0), ("trakt-alice", SERIES_ID, 1)]
    state = {"selected_users": ["u-alice"], "initialized": True}

    summary = await run(
        old_zip(tmp_path, items=items, jellyfin_state=state), store, repo, people, jellyfin_items()
    )

    assert summary.seeded == {"trakt-alice": 2, "trakt-bob": 0}
    alice = by_name(store)["trakt-alice"]
    rows = ledger(repo)
    assert {r["account_id"] for r in rows} == {alice.id}
    assert all(r["origin"] == "import" for r in rows)
    assert all(r["sent_at"] == "2026-12-12T10:00:00+00:00" for r in rows)
    entries = {(e.kind, min(e.tokens)): e for e in store.sent_for(alice.id)}
    assert set(entries) == {("movie", "movie|tmdb:101"), ("episode", "show|tvdb:121361")}
    assert entries[("movie", "movie|tmdb:101")].counts["jellyfin"] == 2
    assert entries[("movie", "movie|tmdb:101")].watched_at == BEFORE

    # The first real sync sends only what came after the sync point and
    # holds the rest (plex-only title) for the backlog preview.
    facts = [f for f in repo.all_facts() if f.account_id in {"jellyfin:u-alice", "plex:alice"}]
    plan = plan_account(
        alice, facts, [], {"jellyfin:u-alice": "jellyfin", "plex:alice": "plex"},
        store.rules(alice.id), store.sent_for(alice.id), timedelta(hours=24), NOW, "auto",
    )
    assert [min(c.tokens) for c in plan.send] == ["movie|tmdb:102"]
    assert [min(c.tokens) for c in plan.hold] == ["movie|tmdb:104"]


@pytest.mark.parametrize(
    "payload",
    [
        b"not a zip at all",
        "no-accounts",
        "bad-json",
        "bad-db",
        "bad-state",
    ],
)
async def test_invalid_zip_writes_nothing(tmp_path, repo, store, people, payload):
    if payload == "no-accounts":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("jellyfin_state.json", "{}")
        payload = buffer.getvalue()
    elif payload in ("bad-json", "bad-db", "bad-state"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            good = json.dumps({"accounts": [{"username": "trakt-alice", "access_token": "a"}]})
            archive.writestr(
                "trakt_accounts.json", "{not json" if payload == "bad-json" else good
            )
            if payload == "bad-db":
                archive.writestr("trakt_sync.db", b"this is not sqlite" * 100)
            if payload == "bad-state":
                archive.writestr("jellyfin_state.json", "[1, 2")
        payload = buffer.getvalue()

    with pytest.raises(TraktImportError):
        await run(payload, store, repo, people, jellyfin_items())

    assert store.list_accounts() == []
    assert repo.kv_get(SOURCE_PEOPLE_KEY, None) is None


async def test_failure_inside_the_transaction_rolls_everything_back(
    tmp_path, repo, store, people, monkeypatch
):
    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "set_source_people", boom)
    with pytest.raises(RuntimeError):
        await run(
            old_zip(tmp_path, items=[("trakt-alice", "tmdb:603", 1)]),
            store, repo, people, jellyfin_items(),
        )

    assert store.list_accounts() == []
    assert repo._conn.execute("SELECT COUNT(*) FROM trakt_rules").fetchone()[0] == 0


async def test_reimport_is_idempotent(tmp_path, repo, store, people):
    repo.replace_facts(
        "jellyfin:u-alice",
        [
            movie("jellyfin:u-alice", 101, BEFORE),
            episode("jellyfin:u-alice", 121361, 1, 1, BEFORE),
        ],
    )
    items = [("trakt-alice", "tmdb:603", 1), ("trakt-alice", SERIES_ID, 1)]
    state = {"selected_users": ["u-alice"], "initialized": True}
    data = old_zip(tmp_path, items=items, jellyfin_state=state)

    first = await run(data, store, repo, people, jellyfin_items())
    snapshot = (
        [(a.username, a.tokens.access_token, a.baseline_at, a.enabled) for a in store.list_accounts()],
        {a.username: store.rules(a.id) for a in store.list_accounts()},
        repo.kv_get(SOURCE_PEOPLE_KEY, None),
        len(ledger(repo)),
    )
    second = await run(data, store, repo, people, jellyfin_items())

    assert first.seeded == {"trakt-alice": 2, "trakt-bob": 0}
    assert second.seeded == {"trakt-alice": 0, "trakt-bob": 0}
    assert second.rules_mapped == first.rules_mapped
    assert (
        [(a.username, a.tokens.access_token, a.baseline_at, a.enabled) for a in store.list_accounts()],
        {a.username: store.rules(a.id) for a in store.list_accounts()},
        repo.kv_get(SOURCE_PEOPLE_KEY, None),
        len(ledger(repo)),
    ) == snapshot
    assert len(store.list_accounts()) == 2


ALICE_SOURCES = {"jellyfin:u-alice": "jellyfin", "plex:alice": "plex"}


def alice_plan(repo, store, account, mode):
    facts = [f for f in repo.all_facts() if f.account_id in ALICE_SOURCES]
    return plan_account(
        account, facts, [], ALICE_SOURCES, store.rules(account.id),
        store.sent_for(account.id), timedelta(hours=24), NOW, mode,
    )


ALICE_ONLY = {"selected_users": ["u-alice"], "initialized": True}


async def test_mixed_source_title_seeded_only_by_jellyfin_date(tmp_path, repo, store, people):
    # Plex before the sync point, Jellyfin after it: the old app never sent this title.
    repo.replace_facts("plex:alice", [movie("plex:alice", 201, BEFORE)])
    repo.replace_facts("jellyfin:u-alice", [movie("jellyfin:u-alice", 201, AFTER)])

    summary = await run(old_zip(tmp_path, jellyfin_state=ALICE_ONLY), store, repo, people)

    assert summary.seeded["trakt-alice"] == 0
    assert ledger(repo) == []
    alice = by_name(store)["trakt-alice"]
    plan = alice_plan(repo, store, alice, "auto")
    assert plan.send == []
    assert [min(c.tokens) for c in plan.hold] == ["movie|tmdb:201"]


async def test_seeded_row_uses_newest_jellyfin_date_up_to_last_synced(
    tmp_path, repo, store, people
):
    later = BEFORE + timedelta(days=10)  # still before LAST
    repo.replace_facts("jellyfin:u-alice", [movie("jellyfin:u-alice", 202, BEFORE)])
    repo.replace_facts("jellyfin:u-bob", [movie("jellyfin:u-bob", 202, later)])
    repo.replace_facts("plex:alice", [movie("plex:alice", 202, BEFORE - timedelta(days=30))])

    summary = await run(old_zip(tmp_path), store, repo, people)

    assert summary.seeded["trakt-alice"] == 1
    alice = by_name(store)["trakt-alice"]
    [entry] = store.sent_for(alice.id)
    assert entry.origin == "import"
    assert entry.watched_at == later


def make_syncer(repo, store, people, settings) -> TraktSyncer:
    tsettings = replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret",
        trakt_api_url="https://trakt.example.local",
    )
    client = TraktClient(tsettings, client=httpx.AsyncClient())
    keeper = TokenKeeper(store, client, now=lambda: NOW)
    return TraktSyncer(repo, store, keeper, client, people, tsettings, now=lambda: NOW)


async def test_import_after_connect_relabels_baseline_rows(
    tmp_path, repo, store, people, settings: Settings
):
    repo.replace_facts("jellyfin:u-alice", [movie("jellyfin:u-alice", 301, BEFORE)])
    connected = NOW - timedelta(days=1)
    aid = store.add_account("trakt-alice", Tokens("a", "r", EXPIRES), connected)
    store.set_source_people([p.id for p in people.list() if p.name == "alice"])
    results = await make_syncer(repo, store, people, settings).run()
    assert results[aid].ok
    assert [e.origin for e in store.sent_for(aid)] == ["baseline"]  # held, not sent

    summary = await run(old_zip(tmp_path, jellyfin_state=ALICE_ONLY), store, repo, people)

    assert summary.seeded["trakt-alice"] == 1
    assert [e.origin for e in store.sent_for(aid)] == ["import"]
    alice = store.get_account(aid)
    assert alice.baseline_at == connected  # it has run before: the baseline stays
    assert alice_plan(repo, store, alice, "backlog").send == []


async def test_import_on_connected_account_without_runs_moves_baseline_back(
    tmp_path, repo, store, people
):
    aid = store.add_account("trakt-alice", Tokens("a", "r", EXPIRES), NOW - timedelta(days=1))

    await run(old_zip(tmp_path), store, repo, people)

    assert store.get_account(aid).baseline_at == LAST


async def test_refuses_import_before_first_refresh(tmp_path, repo, store, people):
    repo._conn.execute("DELETE FROM refresh_runs")
    repo._conn.commit()

    with pytest.raises(TraktImportError, match="trakt.import.error.no_refresh"):
        await run(old_zip(tmp_path), store, repo, people)

    assert store.list_accounts() == []


async def test_warns_when_sources_have_no_jellyfin_facts(tmp_path, repo, store, people):
    repo.replace_facts("plex:alice", [movie("plex:alice", 401, BEFORE)])

    summary = await run(old_zip(tmp_path), store, repo, people)

    assert summary.warnings == [
        ("trakt.import.warning.no_jellyfin_history", {"username": "trakt-alice"})
    ]  # not trakt-bob: no sync point


@pytest.mark.parametrize("error", [KeyError("Id"), ValueError("bad json")])
async def test_jellyfin_lookup_errors_write_nothing(tmp_path, repo, store, people, error):
    class Broken:
        async def items_by_id(self, ids):
            raise error

    with pytest.raises(TraktImportError, match="trakt.import.error.jellyfin"):
        await run(old_zip(tmp_path, items=[("trakt-alice", SERIES_ID, 1)]), store, repo, people, Broken())

    assert store.list_accounts() == []


async def test_reimport_keeps_finished_backlog_state(tmp_path, repo, store, people):
    data = old_zip(tmp_path)
    await run(data, store, repo, people)
    accounts = by_name(store)
    store.set_backlog_state(accounts["trakt-alice"].id, "done")
    store.set_backlog_state(accounts["trakt-bob"].id, "none")

    await run(data, store, repo, people)

    accounts = by_name(store)
    assert accounts["trakt-alice"].backlog_state == "done"
    assert accounts["trakt-bob"].backlog_state == "pending"


async def test_reimport_keeps_enabled_flag_and_newer_tokens(tmp_path, repo, store, people):
    later = EXPIRES + timedelta(days=60)
    alice = store.add_account("trakt-alice", Tokens("fresh-a", "fresh-r", later), NOW)
    store.set_enabled(alice, False)  # the backup has alice enabled
    bob = store.add_account("trakt-bob", Tokens("stale-a", "stale-r", EXPIRES - timedelta(days=5)), NOW)
    store.set_enabled(bob, True)  # the backup has bob disabled

    await run(old_zip(tmp_path), store, repo, people)

    accounts = by_name(store)
    assert accounts["trakt-alice"].enabled is False
    assert accounts["trakt-bob"].enabled is True
    # Alice's own tokens expire later than the backup's: kept.
    assert (accounts["trakt-alice"].tokens.access_token, accounts["trakt-alice"].tokens.expires_at) == (
        "fresh-a", later)
    # Bob's expire earlier: the backup's replace them.
    assert (accounts["trakt-bob"].tokens.access_token, accounts["trakt-bob"].tokens.expires_at) == (
        "access-bob", EXPIRES)


async def test_planning_runs_off_the_event_loop(tmp_path, repo, store, people, monkeypatch):
    import threading

    from divanarr.trakt import importer, sync

    threads: set[str] = set()
    original_plan, original_source = importer.plan_account, sync.source_data

    def plan_spy(*args, **kwargs):
        threads.add(threading.current_thread().name)
        return original_plan(*args, **kwargs)

    def source_spy(*args, **kwargs):
        threads.add(threading.current_thread().name)
        return original_source(*args, **kwargs)

    monkeypatch.setattr(importer, "plan_account", plan_spy)
    monkeypatch.setattr(importer, "source_data", source_spy)
    repo.replace_facts("jellyfin:u-alice", [movie("jellyfin:u-alice", 101, BEFORE)])
    summary = await run(old_zip(tmp_path), store, repo, people)

    assert summary.seeded["trakt-alice"] == 1
    assert threads and threading.main_thread().name not in threads


def _zip_with_db(db: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "trakt_accounts.json",
            json.dumps({"accounts": [{"username": "trakt-alice", "access_token": "a"}]}),
        )
        archive.writestr("trakt_sync.db", db)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "extra",
    [
        "CREATE VIEW sneaky AS SELECT * FROM account_items",
        "CREATE TRIGGER sneaky AFTER INSERT ON account_items BEGIN SELECT 1; END",
    ],
)
async def test_db_with_view_or_trigger_is_refused(tmp_path, repo, store, people, extra):
    path = tmp_path / "crafted.db"
    old_db(path, [("trakt-alice", 1, LAST.timestamp())], [("trakt-alice", "tmdb:603", 1)])
    conn = sqlite3.connect(path)
    conn.execute(extra)
    conn.commit()
    conn.close()
    with pytest.raises(TraktImportError) as caught:
        await run(_zip_with_db(path.read_bytes()), store, repo, people)
    assert str(caught.value) == "trakt.import.error.sqlite"
    assert store.list_accounts() == []


async def test_view_standing_in_for_a_table_is_refused(tmp_path, repo, store, people):
    path = tmp_path / "crafted.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE account_settings (username TEXT, enabled INTEGER, last_synced REAL)")
    # A view that would make every read expensive.
    conn.execute(
        "CREATE VIEW account_items AS WITH RECURSIVE n(i) AS "
        "(SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT 'u' AS username, "
        "'tmdb:' || i AS item_key, 1 AS enabled FROM n"
    )
    conn.commit()
    conn.close()
    with pytest.raises(TraktImportError):
        await run(_zip_with_db(path.read_bytes()), store, repo, people)
    assert store.list_accounts() == []


async def test_reads_over_the_work_budget_are_aborted(tmp_path, repo, store, people, monkeypatch):
    from divanarr.trakt import importer

    monkeypatch.setattr(importer, "QUERY_BUDGET_STEPS", 1)
    items = [("trakt-alice", f"tmdb:{i}", 1) for i in range(5000)]
    with pytest.raises(TraktImportError) as caught:
        await run(old_zip(tmp_path, items=items), store, repo, people)
    assert str(caught.value) == "trakt.import.error.sqlite"
    assert store.list_accounts() == []


async def test_too_many_rows_are_refused(tmp_path, repo, store, people, monkeypatch):
    from divanarr.trakt import importer

    monkeypatch.setattr(importer, "MAX_ROWS", 10)
    items = [("trakt-alice", f"tmdb:{i}", 1) for i in range(11)]
    with pytest.raises(TraktImportError):
        await run(old_zip(tmp_path, items=items), store, repo, people)
    assert store.list_accounts() == []


async def test_parsing_runs_off_the_event_loop(tmp_path, repo, store, people, monkeypatch):
    import threading

    from divanarr.trakt import importer

    seen: list[threading.Thread] = []
    real = importer._parse

    def spy(raw):
        seen.append(threading.current_thread())
        return real(raw)

    monkeypatch.setattr(importer, "_parse", spy)
    await run(old_zip(tmp_path), store, repo, people, jellyfin_items())
    assert seen and seen[0] is not threading.main_thread()


async def test_import_gives_tokens_to_an_account_waiting_for_reconnect(
    tmp_path, repo, store, people
):
    acc = store.add_account(
        "trakt-alice", Tokens("", "", EXPIRES + timedelta(days=365)), LAST
    )
    assert store.get_account(acc).needs_reconnect
    await run(old_zip(tmp_path), store, repo, people, jellyfin_items())
    account = store.get_account(acc)
    assert not account.needs_reconnect
    assert account.tokens.access_token == "access-alice"
