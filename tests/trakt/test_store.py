import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from divanarr.db import Repo, connect, migrate
from divanarr.models import SourceAccount
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens
from divanarr.trakt.store import SentEntry, TokenKeeper, TraktStore

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
BASELINE = datetime(2026, 12, 1, tzinfo=UTC)


def tokens(tag: str = "a", expires: datetime | None = None) -> Tokens:
    return Tokens(f"access-{tag}", f"refresh-{tag}", expires or NOW + timedelta(days=30))


@pytest.fixture
def repo(tmp_path: Path):
    conn = connect(tmp_path / "store.db")
    migrate(conn)
    yield Repo(conn)
    conn.close()


@pytest.fixture
def store(repo: Repo) -> TraktStore:
    return TraktStore(repo)


def entry(token: str, counts: dict | None = None, season=None, episode=None) -> SentEntry:
    return SentEntry(
        id=None,
        kind="movie",
        tokens=frozenset({token}),
        season=season,
        episode=episode,
        watched_at=NOW,
        counts=counts if counts is not None else {"alice": 1},
        origin="auto",
        sent_at=NOW,
    )


def test_add_account_upsert_keeps_rules(store: TraktStore) -> None:
    first = store.add_account("alice", tokens("1"), BASELINE)
    store.set_rule(first, "movie", frozenset({"tmdb:1"}), True)
    store.set_enabled(first, False)
    store.record_sent(first, [entry("tmdb:1")])
    again = store.add_account("alice", tokens("2"), NOW)
    assert again == first
    account = store.get_account(first)
    assert account is not None
    assert account.tokens.access_token == "access-2"
    assert account.enabled is False
    assert account.baseline_at == BASELINE
    assert store.rules(first) == {("movie", "tmdb:1"): True}
    assert len(store.sent_for(first)) == 1
    assert len(store.list_accounts()) == 1


def test_set_rule_writes_all_tokens_and_none_deletes(store: TraktStore) -> None:
    acc = store.add_account("alice", tokens(), BASELINE)
    toks = frozenset({"tmdb:1", "imdb:tt1"})
    store.set_rule(acc, "movie", toks, True)
    assert store.rules(acc) == {("movie", "tmdb:1"): True, ("movie", "imdb:tt1"): True}
    store.set_rule(acc, "movie", toks, False)
    assert set(store.rules(acc).values()) == {False}
    store.set_rule(acc, "movie", toks, None)
    assert store.rules(acc) == {}


def test_record_sent_atomic(store: TraktStore) -> None:
    acc = store.add_account("alice", tokens(), BASELINE)
    with pytest.raises(TypeError):
        store.record_sent(acc, [entry("tmdb:1"), entry("tmdb:2", counts={"x": object()})])
    assert store.sent_for(acc) == []


def test_sent_roundtrip_and_update_counts(store: TraktStore) -> None:
    acc = store.add_account("alice", tokens(), BASELINE)
    store.record_sent(
        acc,
        [entry("tmdb:1", {"alice": 1, "_last": "bob"}), entry("tvdb:9", season=1, episode=2)],
    )
    rows = store.sent_for(acc)
    assert len(rows) == 2
    first = next(r for r in rows if "tmdb:1" in r.tokens)
    assert first.id is not None
    assert first.counts == {"alice": 1, "_last": "bob"}
    assert first.watched_at == NOW and first.sent_at == NOW
    store.update_counts(first.id, {"alice": 2})
    assert next(r for r in store.sent_for(acc) if r.id == first.id).counts == {"alice": 2}
    store.delete_account(acc)
    assert store.sent_for(acc) == []


def test_runs_newest_first(store: TraktStore) -> None:
    acc = store.add_account("alice", tokens(), BASELINE)
    for i in range(12):
        store.record_run(acc, i % 2 == 0, i, 0, "", None)
    runs = store.last_runs(acc)
    assert len(runs) == 10
    assert runs[0]["sent_movies"] == 11
    assert len(store.last_runs(acc, limit=3)) == 3


def test_source_people_empty_means_household(repo: Repo, store: TraktStore) -> None:
    repo.upsert_accounts(
        [
            SourceAccount(id="j1", source="jellyfin", username="alice", server_type="jellyfin", direct=True),
            SourceAccount(id="t1", source="tracearr", username="carol", server_type="plex", direct=False),
        ],
        NOW,
    )
    people = PeopleService(repo)
    people.sync_new_accounts()
    household = [p.id for p in people.list() if p.household]
    friends = [p.id for p in people.list() if not p.household]
    assert household and friends
    assert store.source_people() == household
    store.set_source_people(friends)
    assert store.source_people() == friends
    store.set_source_people([])
    assert store.source_people() == household


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0

    async def refresh(self, old: Tokens) -> Tokens:
        self.calls += 1
        await asyncio.sleep(0.01)
        return tokens("new")


async def test_token_keeper_refreshes_once_under_concurrency(store: TraktStore) -> None:
    acc_id = store.add_account("alice", tokens("old", NOW - timedelta(minutes=1)), BASELINE)
    client = FakeClient()
    keeper = TokenKeeper(store, client, now=lambda: NOW)  # type: ignore[arg-type]
    account = store.get_account(acc_id)
    assert account is not None
    a, b = await asyncio.gather(keeper.fresh(account), keeper.fresh(account))
    assert client.calls == 1
    assert a.access_token == b.access_token == "access-new"


async def test_token_keeper_skips_valid_and_refreshes_within_margin(store: TraktStore) -> None:
    ok = store.add_account("ok", tokens("ok", NOW + timedelta(seconds=61)), BASELINE)
    soon = store.add_account("soon", tokens("soon", NOW + timedelta(seconds=60)), BASELINE)
    client = FakeClient()
    keeper = TokenKeeper(store, client, now=lambda: NOW)  # type: ignore[arg-type]
    acc_ok, acc_soon = store.get_account(ok), store.get_account(soon)
    assert acc_ok and acc_soon
    assert (await keeper.fresh(acc_ok)).access_token == "access-ok"
    assert client.calls == 0
    assert (await keeper.fresh(acc_soon)).access_token == "access-new"
    assert client.calls == 1


async def test_token_keeper_persists_before_return(store: TraktStore) -> None:
    acc_id = store.add_account("alice", tokens("old", NOW - timedelta(minutes=1)), BASELINE)
    keeper = TokenKeeper(store, FakeClient(), now=lambda: NOW)  # type: ignore[arg-type]
    account = store.get_account(acc_id)
    assert account is not None
    await keeper.fresh(account)
    saved = store.get_account(acc_id)
    assert saved is not None and saved.tokens.access_token == "access-new"


async def test_token_keeper_refuses_an_account_without_tokens(store: TraktStore) -> None:
    from divanarr.trakt.client import TraktError

    acc_id = store.add_account("alice", Tokens("", "", NOW - timedelta(minutes=1)), BASELINE)
    client = FakeClient()
    keeper = TokenKeeper(store, client, now=lambda: NOW)  # type: ignore[arg-type]
    account = store.get_account(acc_id)
    assert account is not None and account.needs_reconnect
    with pytest.raises(TraktError) as caught:
        await keeper.fresh(account, force=True)
    assert caught.value.kind == "auth"
    assert client.calls == 0


def test_clear_all_tokens_marks_every_account_for_reconnect(store: TraktStore) -> None:
    a = store.add_account("alice", tokens("a"), BASELINE)
    b = store.add_account("bob", tokens("b"), BASELINE)
    assert not store.get_account(a).needs_reconnect
    store.clear_all_tokens()
    for acc in (a, b):
        account = store.get_account(acc)
        assert account.needs_reconnect
        assert account.tokens.access_token == account.tokens.refresh_token == ""


def _count(repo: Repo, table: str) -> int:
    return repo.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_deleting_an_account_cascades_everything(repo: Repo, store: TraktStore) -> None:
    keep = store.add_account("bob", tokens("b"), BASELINE)
    store.record_run(keep, True, 0, 0, "[]", None)
    for delete in (store.delete_account, None):
        acc = store.add_account("alice", tokens("a"), BASELINE)
        store.set_rule(acc, "movie", frozenset({"movie|tmdb:1"}), True)
        store.record_sent(acc, [entry("movie|tmdb:1"), entry("movie|tmdb:2")])
        store.record_run(acc, True, 1, 0, "[]", None)
        if delete is not None:
            delete(acc)
        else:  # the schema alone cascades, without the store's help
            with repo.transaction():
                repo.conn.execute("DELETE FROM trakt_accounts WHERE id = ?", (acc,))
        assert store.get_account(acc) is None
        assert store.rules(acc) == {} and store.sent_for(acc) == []
        assert (_count(repo, "trakt_rules"), _count(repo, "trakt_sent")) == (0, 0)
        assert _count(repo, "trakt_sent_tokens") == 0
        assert store.last_runs(acc) == []
        assert len(store.last_runs(keep)) == 1


def test_record_run_keeps_the_last_50_per_account(store: TraktStore) -> None:
    a = store.add_account("alice", tokens("a"), BASELINE)
    b = store.add_account("bob", tokens("b"), BASELINE)
    store.record_run(b, True, 0, 0, "[]", None)
    for n in range(55):
        store.record_run(a, True, n, 0, "[]", None)
    runs = store.last_runs(a, 100)
    assert len(runs) == 50
    assert [r["sent_movies"] for r in runs] == list(range(54, 4, -1))
    assert len(store.last_runs(b, 100)) == 1


def test_trakt_schema_constraints(repo: Repo) -> None:
    import sqlite3

    conn = repo.conn
    conn.execute(
        "INSERT INTO trakt_accounts (username, access_token, refresh_token, expires_at, baseline_at) "
        "VALUES ('x', 'a', 'r', '2026-01-01', '2026-01-01')"
    )
    for sql in (
        "INSERT INTO trakt_rules (account_id, kind, token, send) VALUES (NULL, 'movie', 't', 1)",
        "INSERT INTO trakt_rules (account_id, kind, token, send) VALUES (1, NULL, 't', 1)",
        "INSERT INTO trakt_runs (account_id, started_at) VALUES (NULL, '2026-01-01')",
        "INSERT INTO trakt_runs (account_id, started_at) VALUES (99, '2026-01-01')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
    conn.rollback()
    indexes = {r["name"]: r["tbl_name"] for r in conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'")}
    assert any(
        table == "trakt_sent" and [c["name"] for c in conn.execute(f"PRAGMA index_info({name})")] == ["account_id"]
        for name, table in indexes.items()
    )


def _title(kind: str, title_id: str, *tokens: str):
    from divanarr.trakt.titles import RuleTitle

    return RuleTitle(title_id, kind, title_id, None, None, frozenset(tokens), NOW)  # type: ignore[arg-type]


def test_new_account_starts_with_initial_defaults(store: TraktStore) -> None:
    from divanarr.trakt.planner import INITIAL_DEFAULTS, Defaults

    acc = store.get_account(store.add_account("alice", tokens(), BASELINE))
    assert acc is not None
    assert (acc.default_movie_send, acc.default_show_send) == (True, False)
    assert acc.defaults == Defaults(movie=True, show=False) == INITIAL_DEFAULTS


def test_set_default_pins_unruled_known_titles_to_the_old_value(store: TraktStore) -> None:
    a = store.add_account("alice", tokens(), BASELINE)
    other = store.add_account("bob", tokens("b"), BASELINE)
    store.set_rule(a, "show", frozenset({"show|tvdb:2"}), True)  # explicit: left alone
    known = [
        _title("show", "s1", "show|tvdb:1", "show|tmdb:1"),
        _title("show", "s2", "show|tvdb:2"),
        _title("movie", "m1", "movie|tmdb:9"),  # other kind: untouched
    ]
    store.set_default(a, "show", True, known)
    acc = store.get_account(a)
    assert acc is not None and acc.default_show_send is True and acc.default_movie_send is True
    assert store.rules(a) == {
        ("show", "show|tvdb:1"): False,
        ("show", "show|tmdb:1"): False,
        ("show", "show|tvdb:2"): True,
    }
    assert store.rules(other) == {}  # another account is not touched


def test_set_default_to_the_same_value_writes_nothing(store: TraktStore) -> None:
    a = store.add_account("alice", tokens(), BASELINE)
    store.set_default(a, "movie", True, [_title("movie", "m1", "movie|tmdb:9")])
    assert store.rules(a) == {}
    assert store.get_account(a).default_movie_send is True  # type: ignore[union-attr]


def test_set_default_back_and_forth_keeps_pins_and_new_titles_follow(store: TraktStore) -> None:
    from divanarr.trakt.titles import receives

    a = store.add_account("alice", tokens(), BASELINE)
    old = _title("movie", "m1", "movie|tmdb:1")
    store.set_default(a, "movie", False, [old])  # X -> Y: m1 pinned to Send
    assert store.rules(a) == {("movie", "movie|tmdb:1"): True}
    later = _title("movie", "m2", "movie|tmdb:2")  # first seen after the change
    acc = store.get_account(a)
    assert acc is not None
    assert receives("movie", later.tokens, store.rules(a), acc.defaults) is False
    store.set_default(a, "movie", True, [old, later])  # Y -> X: m2 pinned to Block
    assert store.rules(a) == {
        ("movie", "movie|tmdb:1"): True,
        ("movie", "movie|tmdb:2"): False,
    }
    acc = store.get_account(a)
    assert acc is not None and acc.defaults.movie is True
    assert receives("movie", old.tokens, store.rules(a), acc.defaults) is True
    assert receives("movie", later.tokens, store.rules(a), acc.defaults) is False


def test_set_default_unknown_account_raises_lookup_error(store: TraktStore) -> None:
    with pytest.raises(LookupError):
        store.set_default(999, "movie", False, [_title("movie", "m1", "movie|tmdb:9")])


def test_set_default_invalid_kind_raises_value_error(store: TraktStore) -> None:
    a = store.add_account("alice", tokens(), BASELINE)
    with pytest.raises(ValueError):
        store.set_default(a, "episode", True, [])  # type: ignore[arg-type]
    assert store.get_account(a).defaults.show is False  # type: ignore[union-attr]
