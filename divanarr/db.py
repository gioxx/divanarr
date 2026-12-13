from __future__ import annotations

import contextlib
import functools
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from divanarr.library import LibraryItem
from divanarr.models import ExternalIds, Play, SeasonInfo, SourceAccount, WatchFact

_MIGRATION_1 = """
CREATE TABLE accounts (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    username TEXT NOT NULL,
    server_type TEXT NOT NULL,
    direct INTEGER NOT NULL,
    last_seen TEXT
);
CREATE TABLE people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL
);
CREATE TABLE person_accounts (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE
);
CREATE TABLE kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE watch_facts (
    account_id TEXT REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT,
    title TEXT,
    year INTEGER,
    ids TEXT,
    season INTEGER,
    episode INTEGER,
    watched_at TEXT,
    play_count INTEGER,
    runtime_minutes INTEGER,
    rating REAL,
    poster TEXT,
    show_title TEXT
);
CREATE INDEX idx_watch_facts_account ON watch_facts(account_id);
CREATE TABLE seasons (
    show_ids TEXT,
    show_title TEXT,
    season INTEGER,
    episode_count INTEGER,
    source TEXT,
    poster TEXT
);
CREATE TABLE refresh_runs (
    id INTEGER PRIMARY KEY,
    source TEXT,
    started_at TEXT,
    finished_at TEXT,
    ok INTEGER,
    error TEXT,
    facts INTEGER
);
"""

_MIGRATION_2 = """
CREATE TABLE trakt_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    baseline_at TEXT NOT NULL,
    backlog_state TEXT NOT NULL DEFAULT 'none'
);
CREATE TABLE trakt_rules (
    account_id INTEGER NOT NULL REFERENCES trakt_accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('movie', 'show')),
    token TEXT NOT NULL,
    send INTEGER NOT NULL,
    PRIMARY KEY (account_id, kind, token)
);
CREATE TABLE trakt_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER REFERENCES trakt_accounts(id) ON DELETE CASCADE,
    kind TEXT,
    season INTEGER,
    episode INTEGER,
    watched_at TEXT NOT NULL,
    counts TEXT NOT NULL,
    origin TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE INDEX idx_trakt_sent_account ON trakt_sent(account_id);
CREATE TABLE trakt_sent_tokens (
    sent_id INTEGER REFERENCES trakt_sent(id) ON DELETE CASCADE,
    token TEXT NOT NULL
);
CREATE INDEX idx_trakt_sent_tokens_token ON trakt_sent_tokens(token);
CREATE TABLE trakt_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES trakt_accounts(id) ON DELETE CASCADE,
    started_at TEXT,
    ok INTEGER,
    sent_movies INTEGER,
    sent_episodes INTEGER,
    skipped TEXT,
    error TEXT
);
CREATE TABLE tracearr_plays (
    play_id TEXT PRIMARY KEY,
    tracearr_user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT,
    show_title TEXT,
    year INTEGER,
    ids TEXT NOT NULL,
    show_media_id TEXT,
    season INTEGER,
    episode INTEGER,
    started_at TEXT NOT NULL,
    stopped_at TEXT,
    watched INTEGER NOT NULL
);
"""

_MIGRATION_3 = """
CREATE TABLE library_items (
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    ids TEXT NOT NULL,
    season INTEGER,
    episode INTEGER
);
CREATE INDEX idx_library_items_source ON library_items (source);
CREATE TABLE library_sources (
    source TEXT PRIMARY KEY,
    refreshed_at TEXT NOT NULL,
    items INTEGER NOT NULL
);
"""

# Per-account Trakt defaults for titles without a rule: movies Send, shows Block.
_MIGRATION_4 = """
ALTER TABLE trakt_accounts ADD COLUMN default_movie_send INTEGER NOT NULL DEFAULT 1;
ALTER TABLE trakt_accounts ADD COLUMN default_show_send INTEGER NOT NULL DEFAULT 0;
"""

# Quick links to the user's other services, shown in the sidebar (see divanarr/links.py).
_MIGRATION_5 = """
CREATE TABLE links (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    icon TEXT NOT NULL,
    position INTEGER NOT NULL
);
"""

# Source errors used to hold httpx messages, whose URLs map the LAN: withhold those rows.
_MIGRATION_6 = """
UPDATE refresh_runs SET error = 'code:hidden' WHERE error LIKE '%://%';
"""
_MIGRATIONS: list[str] = [
    _MIGRATION_1, _MIGRATION_2, _MIGRATION_3, _MIGRATION_4, _MIGRATION_5, _MIGRATION_6,
]
SCHEMA_VERSION = len(_MIGRATIONS)


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, script in enumerate(_MIGRATIONS, start=1):
        if version <= current:
            continue
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")


def utc_iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def parse_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(UTC)


_M = TypeVar("_M", bound=Callable[..., Any])


def _locked(method: _M) -> _M:
    @functools.wraps(method)
    def wrapper(self: Repo, *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            return method(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


class Repo:
    """Data access over one shared connection.

    The connection is used from the event loop and from threadpool routes. Every
    method holds `lock` for its whole run, so no caller sees another's uncommitted
    statements. `transaction()` groups several write methods into one commit.
    """

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock | None = None) -> None:
        self._conn = conn
        self.lock = lock if lock is not None else threading.RLock()
        self._depth = 0

    @property
    def conn(self) -> sqlite3.Connection:
        """The shared connection, for stores built on this repo. Hold `lock` to use it."""
        return self._conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Hold the lock and commit once at the end (roll back on error); nests."""
        with self.lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self._depth = 1
            try:
                with self._conn:
                    yield
            finally:
                self._depth = 0

    def upsert_accounts(self, accounts: list[SourceAccount], seen_at: datetime) -> None:
        seen = utc_iso(seen_at)
        rows = [(a.id, a.source, a.username, a.server_type, int(a.direct), seen) for a in accounts]
        with self.transaction():
            self._conn.executemany(
                """
                INSERT INTO accounts (id, source, username, server_type, direct, last_seen)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    username = excluded.username,
                    server_type = excluded.server_type,
                    direct = excluded.direct,
                    last_seen = excluded.last_seen
                """,
                rows,
            )

    @_locked
    def list_accounts(self) -> list[SourceAccount]:
        rows = self._conn.execute(
            "SELECT id, source, username, server_type, direct FROM accounts ORDER BY id"
        ).fetchall()
        return [
            SourceAccount(
                id=r["id"],
                source=r["source"],
                username=r["username"],
                server_type=r["server_type"],
                direct=bool(r["direct"]),
            )
            for r in rows
        ]

    def replace_facts(self, account_id: str, facts: list[WatchFact]) -> None:
        if any(f.account_id != account_id for f in facts):
            raise ValueError("every fact must belong to the account being replaced")
        rows = [
            (
                f.account_id,
                f.kind,
                f.title,
                f.year,
                f.ids.to_json(),
                f.season,
                f.episode,
                utc_iso(f.watched_at) if f.watched_at is not None else None,
                f.play_count,
                f.runtime_minutes,
                f.rating,
                f.poster,
                f.show_title,
            )
            for f in facts
        ]
        with self.transaction():
            self._conn.execute("DELETE FROM watch_facts WHERE account_id = ?", (account_id,))
            self._conn.executemany(
                """
                INSERT INTO watch_facts (
                    account_id, kind, title, year, ids, season, episode, watched_at,
                    play_count, runtime_minutes, rating, poster, show_title
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    @_locked
    def all_facts(self) -> list[WatchFact]:
        rows = self._conn.execute("SELECT * FROM watch_facts ORDER BY rowid").fetchall()
        return [
            WatchFact(
                account_id=r["account_id"],
                kind=r["kind"],
                title=r["title"],
                year=r["year"],
                ids=ExternalIds.from_json(r["ids"]),
                season=r["season"],
                episode=r["episode"],
                watched_at=parse_utc(r["watched_at"]),
                play_count=r["play_count"],
                runtime_minutes=r["runtime_minutes"],
                rating=r["rating"],
                poster=r["poster"],
                show_title=r["show_title"],
            )
            for r in rows
        ]

    def replace_library(self, source: str, items: list[LibraryItem], at: datetime) -> None:
        rows = [(source, i.kind, i.ids.to_json(), i.season, i.episode) for i in items]
        with self.transaction():
            self._conn.execute("DELETE FROM library_items WHERE source = ?", (source,))
            self._conn.executemany(
                """
                INSERT INTO library_items (source, kind, ids, season, episode)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.execute(
                """
                INSERT INTO library_sources (source, refreshed_at, items) VALUES (?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    refreshed_at = excluded.refreshed_at, items = excluded.items
                """,
                (source, utc_iso(at), len(items)),
            )

    @_locked
    def library_items(self) -> list[LibraryItem]:
        rows = self._conn.execute("SELECT * FROM library_items ORDER BY rowid").fetchall()
        return [
            LibraryItem(
                kind=r["kind"],
                ids=ExternalIds.from_json(r["ids"]),
                season=r["season"],
                episode=r["episode"],
            )
            for r in rows
        ]

    @_locked
    def library_rows(self) -> list[tuple[str, str, int | None, int | None]]:
        """Raw distinct (kind, ids JSON, season, episode) rows; parse them outside the lock."""
        rows = self._conn.execute(
            "SELECT DISTINCT kind, ids, season, episode FROM library_items"
        ).fetchall()
        return [(r[0], r[1], r[2], r[3]) for r in rows]

    @_locked
    def library_sources(self) -> dict[str, tuple[datetime, int]]:
        rows = self._conn.execute(
            "SELECT source, refreshed_at, items FROM library_sources"
        ).fetchall()
        return {r["source"]: (parse_utc(r["refreshed_at"]), r["items"]) for r in rows}

    def replace_seasons(self, source: str, seasons: list[SeasonInfo]) -> None:
        rows = [
            (s.show_ids.to_json(), s.show_title, s.season, s.episode_count, s.source, s.poster)
            for s in seasons
        ]
        with self.transaction():
            self._conn.execute("DELETE FROM seasons WHERE source = ?", (source,))
            self._conn.executemany(
                """
                INSERT INTO seasons (show_ids, show_title, season, episode_count, source, poster)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    @_locked
    def all_seasons(self) -> list[SeasonInfo]:
        rows = self._conn.execute("SELECT * FROM seasons ORDER BY rowid").fetchall()
        return [
            SeasonInfo(
                show_ids=ExternalIds.from_json(r["show_ids"]),
                show_title=r["show_title"],
                season=r["season"],
                episode_count=r["episode_count"],
                source=r["source"],
                poster=r["poster"],
            )
            for r in rows
        ]

    def upsert_plays(self, plays: list[Play]) -> None:
        rows = [
            (
                p.play_id, p.tracearr_user_id, p.kind, p.title, p.show_title, p.year,
                p.ids.to_json(), p.show_media_id, p.season, p.episode,
                utc_iso(p.started_at),
                utc_iso(p.stopped_at) if p.stopped_at is not None else None,
                int(p.watched), int(p.ids.is_empty()),
            )
            for p in plays
        ]
        with self.transaction():
            self._conn.executemany(
                """
                INSERT INTO tracearr_plays (
                    play_id, tracearr_user_id, kind, title, show_title, year, ids,
                    show_media_id, season, episode, started_at, stopped_at, watched
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(play_id) DO UPDATE SET
                    tracearr_user_id = excluded.tracearr_user_id,
                    kind = excluded.kind,
                    title = excluded.title,
                    show_title = excluded.show_title,
                    year = excluded.year,
                    ids = CASE WHEN ? THEN tracearr_plays.ids ELSE excluded.ids END,
                    show_media_id = excluded.show_media_id,
                    season = excluded.season,
                    episode = excluded.episode,
                    started_at = excluded.started_at,
                    stopped_at = excluded.stopped_at,
                    watched = excluded.watched
                """,
                rows,
            )

    @staticmethod
    def _play_from_row(r: sqlite3.Row) -> Play:
        return Play(
            play_id=r["play_id"],
            tracearr_user_id=r["tracearr_user_id"],
            kind=r["kind"],
            title=r["title"] or "",
            show_title=r["show_title"],
            year=r["year"],
            ids=ExternalIds.from_json(r["ids"]),
            show_media_id=r["show_media_id"],
            season=r["season"],
            episode=r["episode"],
            started_at=parse_utc(r["started_at"]),
            stopped_at=parse_utc(r["stopped_at"]),
            watched=bool(r["watched"]),
        )

    @_locked
    def all_plays(self) -> list[Play]:
        rows = self._conn.execute(
            "SELECT * FROM tracearr_plays ORDER BY started_at, play_id"
        ).fetchall()
        return [self._play_from_row(r) for r in rows]

    @_locked
    def plays_since(self, since: datetime) -> list[Play]:
        rows = self._conn.execute(
            "SELECT * FROM tracearr_plays WHERE started_at >= ? ORDER BY started_at, play_id",
            (utc_iso(since),),
        ).fetchall()
        return [self._play_from_row(r) for r in rows]

    @_locked
    def latest_play_started_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(started_at) AS m FROM tracearr_plays").fetchone()
        return parse_utc(row["m"])

    @_locked
    def kv_get(self, key: str, default: Any) -> Any:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return json.loads(row["value"])

    def kv_set(self, key: str, value: Any) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    def kv_delete(self, key: str) -> None:
        with self.transaction():
            self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))

    def record_run(
        self,
        source: str,
        started_at: datetime,
        finished_at: datetime,
        ok: bool,
        error: str | None,
        facts: int,
    ) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO refresh_runs (source, started_at, finished_at, ok, error, facts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source, utc_iso(started_at), utc_iso(finished_at), int(ok), error, facts),
            )

    @_locked
    def last_runs(self) -> dict[str, dict]:
        rows = self._conn.execute(
            """
            SELECT source, started_at, finished_at, ok, error, facts
            FROM refresh_runs AS r
            WHERE id = (SELECT MAX(id) FROM refresh_runs WHERE source = r.source)
            """
        ).fetchall()
        return {
            r["source"]: {
                "started_at": parse_utc(r["started_at"]),
                "finished_at": parse_utc(r["finished_at"]),
                "ok": bool(r["ok"]),
                "error": r["error"],
                "facts": r["facts"],
            }
            for r in rows
        }

    @_locked
    def last_success_at(self) -> datetime | None:
        rows = self._conn.execute(
            "SELECT finished_at FROM refresh_runs WHERE ok = 1"
        ).fetchall()
        finished = [parse_utc(r["finished_at"]) for r in rows]
        return max(finished, default=None)

    def create_person(self, name: str) -> int:
        with self.transaction():
            cur = self._conn.execute("INSERT INTO people (name) VALUES (?)", (name,))
        assert cur.lastrowid is not None
        return cur.lastrowid

    @_locked
    def list_people(self) -> list[tuple[int, str]]:
        rows = self._conn.execute("SELECT id, name FROM people ORDER BY id").fetchall()
        return [(r["id"], r["name"]) for r in rows]

    @_locked
    def person_accounts(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT account_id, person_id FROM person_accounts").fetchall()
        return {r["account_id"]: r["person_id"] for r in rows}

    def assign_account(self, account_id: str, person_id: int) -> None:
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO person_accounts (account_id, person_id) VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET person_id = excluded.person_id
                """,
                (account_id, person_id),
            )

    def rename_person(self, person_id: int, name: str) -> bool:
        with self.transaction():
            cur = self._conn.execute("UPDATE people SET name = ? WHERE id = ?", (name, person_id))
        return cur.rowcount > 0

    def delete_person(self, person_id: int) -> None:
        with self.transaction():
            self._conn.execute("DELETE FROM people WHERE id = ?", (person_id,))
