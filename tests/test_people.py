from datetime import UTC, datetime
from pathlib import Path

import pytest

from divanarr.db import Repo, connect, migrate
from divanarr.models import SourceAccount
from divanarr.people import PeopleService, propose_people

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path):
    connection = connect(tmp_path / "people.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn) -> Repo:
    return Repo(conn)


@pytest.fixture
def svc(repo) -> PeopleService:
    return PeopleService(repo)


def _acc(account_id: str, source: str, username: str, direct: bool) -> SourceAccount:
    return SourceAccount(
        id=account_id,
        source=source,
        username=username,
        server_type="plex" if source == "plex" else "jellyfin",
        direct=direct,
    )


def _sync(repo: Repo, *accounts: SourceAccount) -> None:
    repo.upsert_accounts(list(accounts), seen_at=NOW)


def test_proposal_groups_same_username_across_sources():
    accounts = [
        _acc("jf-alice", "jellyfin", "alice", True),
        _acc("plex-alice", "plex", "alice", True),
        _acc("tr-alice", "tracearr", "Alice", False),
        _acc("tr-bob", "tracearr", "bob", False),
    ]

    proposals = propose_people(accounts)

    assert proposals == [
        ("alice", ["jf-alice", "plex-alice", "tr-alice"]),
        ("bob", ["tr-bob"]),
    ]


def test_sync_never_moves_assigned_accounts(repo, svc):
    _sync(repo, _acc("jf-alice", "jellyfin", "alice", True))
    svc.sync_new_accounts()
    _sync(repo, _acc("tr-alice", "tracearr", "alice", False))
    svc.sync_new_accounts()
    alice = svc.list()[0]
    assert {a.id for a in alice.accounts} == {"jf-alice", "tr-alice"}

    svc.move_account("tr-alice", None)
    _sync(repo, _acc("plex-alice", "plex", "alice", True))
    svc.sync_new_accounts()

    by_account = repo.person_accounts()
    assert by_account["tr-alice"] != by_account["jf-alice"]
    assert by_account["jf-alice"] == alice.id
    assert by_account["plex-alice"] == alice.id


def test_move_to_new_person_and_cleanup_empty(repo, svc):
    _sync(
        repo,
        _acc("jf-alice", "jellyfin", "alice", True),
        _acc("tr-alice", "tracearr", "alice", False),
    )
    svc.sync_new_accounts()
    assert len(svc.list()) == 1

    svc.move_account("tr-alice", None)
    people = svc.list()
    assert len(people) == 2
    assert sorted(len(p.accounts) for p in people) == [1, 1]

    original = next(p for p in people if any(a.id == "jf-alice" for a in p.accounts))
    svc.move_account("jf-alice", next(p.id for p in people if p.id != original.id))

    remaining = svc.list()
    assert len(remaining) == 1
    assert {a.id for a in remaining[0].accounts} == {"jf-alice", "tr-alice"}
    assert original.id not in {p.id for p in remaining}


def test_move_account_rejects_unknown_ids(repo, svc):
    _sync(repo, _acc("jf-alice", "jellyfin", "alice", True))
    svc.sync_new_accounts()

    with pytest.raises(ValueError):
        svc.move_account("jf-alice", 999)
    with pytest.raises(ValueError):
        svc.move_account("no-such-account", None)


def test_monitored_defaults_to_household_only(repo, svc):
    _sync(
        repo,
        _acc("jf-alice", "jellyfin", "alice", True),
        _acc("tr-bob", "tracearr", "bob", False),
    )
    svc.sync_new_accounts()
    alice = next(p for p in svc.list() if p.name == "alice")

    assert svc.monitored() == [alice.id]


def test_set_monitored_drops_unknown_ids(repo, svc):
    _sync(repo, _acc("jf-alice", "jellyfin", "alice", True))
    svc.sync_new_accounts()
    alice = svc.list()[0]

    svc.set_monitored([alice.id, 999])

    assert repo.kv_get("watched_by_all.people", None) == [alice.id]
    assert svc.monitored() == [alice.id]


def test_rename_strips_and_validates(repo, svc):
    _sync(repo, _acc("jf-alice", "jellyfin", "alice", True))
    svc.sync_new_accounts()
    alice = svc.list()[0]

    svc.rename(alice.id, "  Alice  ")
    assert svc.list()[0].name == "Alice"

    with pytest.raises(ValueError):
        svc.rename(alice.id, "   ")
    with pytest.raises(ValueError):
        svc.rename(alice.id, "x" * 61)
    with pytest.raises(ValueError):
        svc.rename(999, "Nobody")

    svc.rename(alice.id, "x" * 60)
    assert svc.list()[0].name == "x" * 60


def test_list_orders_household_first_then_name(repo, svc):
    _sync(
        repo,
        _acc("jf-zed", "jellyfin", "Zed", True),
        _acc("jf-bob", "jellyfin", "bob", True),
        _acc("tr-carol", "tracearr", "carol", False),
        _acc("tr-anna", "tracearr", "Anna", False),
    )
    svc.sync_new_accounts()

    assert [p.name for p in svc.list()] == ["bob", "Zed", "Anna", "carol"]


def test_monitored_ignores_deleted_people(repo, svc):
    _sync(
        repo,
        _acc("jf-alice", "jellyfin", "alice", True),
        _acc("jf-bob", "jellyfin", "bob", True),
    )
    svc.sync_new_accounts()
    people = {p.name: p.id for p in svc.list()}
    svc.set_monitored([people["alice"], people["bob"]])

    svc.move_account("jf-bob", people["alice"])

    assert svc.monitored() == [people["alice"]]


def test_monitored_falls_back_to_household_when_selection_is_gone(repo, svc):
    _sync(
        repo,
        _acc("jf-alice", "jellyfin", "alice", True),
        _acc("tr-bob", "tracearr", "bob", False),
    )
    svc.sync_new_accounts()
    people = {p.name: p.id for p in svc.list()}
    svc.set_monitored([people["bob"]])
    svc.move_account("tr-bob", people["alice"])

    assert svc.monitored() == [people["alice"]]
