from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from divanarr.db import Repo, _parse_utc, _utc_iso
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient

SOURCE_PEOPLE_KEY = "trakt.source_people"
REFRESH_MARGIN = timedelta(seconds=60)
MAX_RUNS = 50  # run records kept per account


@dataclass
class TraktAccount:
    id: int
    username: str
    tokens: Tokens
    enabled: bool
    baseline_at: datetime
    backlog_state: str


@dataclass
class SentEntry:
    """A ledger row. `counts` keys starting with `_` are metadata (e.g. `_last`)."""

    id: int | None
    kind: str
    tokens: frozenset[str]
    season: int | None
    episode: int | None
    watched_at: datetime
    counts: dict[str, int | str]
    origin: str
    sent_at: datetime


def _require(value: str | None) -> datetime:
    parsed = _parse_utc(value)
    if parsed is None:
        raise ValueError("missing timestamp")
    return parsed


class TraktStore:
    def __init__(self, repo: Repo) -> None:
        self.rebind(repo)

    def rebind(self, repo: Repo) -> None:
        """Point at a new repo (after the database file was replaced)."""
        self._repo = repo
        self._conn = repo._conn

    def _account(self, row: Any) -> TraktAccount:
        return TraktAccount(
            id=row["id"],
            username=row["username"],
            tokens=Tokens(row["access_token"], row["refresh_token"], _require(row["expires_at"])),
            enabled=bool(row["enabled"]),
            baseline_at=_require(row["baseline_at"]),
            backlog_state=row["backlog_state"],
        )

    def add_account(self, username: str, tokens: Tokens, baseline_at: datetime) -> int:
        with self._repo.transaction():
            row = self._conn.execute(
                "SELECT id FROM trakt_accounts WHERE username = ?", (username,)
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE trakt_accounts SET access_token = ?, refresh_token = ?, "
                    "expires_at = ? WHERE id = ?",
                    (tokens.access_token, tokens.refresh_token, _utc_iso(tokens.expires_at), row["id"]),
                )
                return int(row["id"])
            cur = self._conn.execute(
                "INSERT INTO trakt_accounts "
                "(username, access_token, refresh_token, expires_at, baseline_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    username,
                    tokens.access_token,
                    tokens.refresh_token,
                    _utc_iso(tokens.expires_at),
                    _utc_iso(baseline_at),
                ),
            )
            return int(cur.lastrowid)  # type: ignore[arg-type]

    def list_accounts(self) -> list[TraktAccount]:
        with self._repo.lock:
            rows = self._conn.execute("SELECT * FROM trakt_accounts ORDER BY id").fetchall()
            return [self._account(r) for r in rows]

    def get_account(self, account_id: int) -> TraktAccount | None:
        with self._repo.lock:
            row = self._conn.execute(
                "SELECT * FROM trakt_accounts WHERE id = ?", (account_id,)
            ).fetchone()
            return self._account(row) if row else None

    def save_tokens(self, account_id: int, tokens: Tokens) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_accounts SET access_token = ?, refresh_token = ?, expires_at = ? "
                "WHERE id = ?",
                (tokens.access_token, tokens.refresh_token, _utc_iso(tokens.expires_at), account_id),
            )

    def set_enabled(self, account_id: int, enabled: bool) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_accounts SET enabled = ? WHERE id = ?", (int(enabled), account_id)
            )

    def set_backlog_state(self, account_id: int, state: str) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_accounts SET backlog_state = ? WHERE id = ?", (state, account_id)
            )

    def set_baseline(self, account_id: int, baseline_at: datetime) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_accounts SET baseline_at = ? WHERE id = ?",
                (_utc_iso(baseline_at), account_id),
            )

    def reset_all_accounts(self, baseline_at: datetime) -> None:
        """After a restore: every account starts again from `baseline_at`.

        The restored ledger may lack titles sent after the backup was taken. A new
        baseline holds them instead of sending them again, and a pending backlog
        lets the preview, which checks what Trakt already has, offer the rest.
        """
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_accounts SET baseline_at = ?, backlog_state = 'pending'",
                (_utc_iso(baseline_at),),
            )

    def delete_account(self, account_id: int) -> None:
        """Delete the account; the schema cascades its rules, ledger and runs."""
        with self._repo.transaction():
            self._conn.execute("DELETE FROM trakt_accounts WHERE id = ?", (account_id,))

    def rules(self, account_id: int) -> dict[tuple[str, str], bool]:
        with self._repo.lock:
            rows = self._conn.execute(
                "SELECT kind, token, send FROM trakt_rules WHERE account_id = ?", (account_id,)
            ).fetchall()
            return {(r["kind"], r["token"]): bool(r["send"]) for r in rows}

    def set_rule(
        self, account_id: int, kind: str, tokens: frozenset[str], send: bool | None
    ) -> None:
        with self._repo.transaction():
            for token in tokens:
                if send is None:
                    self._conn.execute(
                        "DELETE FROM trakt_rules WHERE account_id = ? AND kind = ? AND token = ?",
                        (account_id, kind, token),
                    )
                else:
                    self._conn.execute(
                        "INSERT INTO trakt_rules (account_id, kind, token, send) "
                        "VALUES (?, ?, ?, ?) ON CONFLICT(account_id, kind, token) "
                        "DO UPDATE SET send = excluded.send",
                        (account_id, kind, token, int(send)),
                    )

    def sent_for(self, account_id: int) -> list[SentEntry]:
        with self._repo.lock:
            rows = self._conn.execute(
                "SELECT * FROM trakt_sent WHERE account_id = ? ORDER BY id", (account_id,)
            ).fetchall()
            by_id: dict[int, set[str]] = {}
            for t in self._conn.execute(
                "SELECT st.sent_id, st.token FROM trakt_sent_tokens st "
                "JOIN trakt_sent s ON s.id = st.sent_id WHERE s.account_id = ?",
                (account_id,),
            ):
                by_id.setdefault(t["sent_id"], set()).add(t["token"])
            return [
                SentEntry(
                    id=r["id"],
                    kind=r["kind"],
                    tokens=frozenset(by_id.get(r["id"], set())),
                    season=r["season"],
                    episode=r["episode"],
                    watched_at=_require(r["watched_at"]),
                    counts=json.loads(r["counts"]),
                    origin=r["origin"],
                    sent_at=_require(r["sent_at"]),
                )
                for r in rows
            ]

    def record_sent(self, account_id: int, entries: list[SentEntry]) -> None:
        with self._repo.transaction():
            for e in entries:
                cur = self._conn.execute(
                    "INSERT INTO trakt_sent "
                    "(account_id, kind, season, episode, watched_at, counts, origin, sent_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        account_id,
                        e.kind,
                        e.season,
                        e.episode,
                        _utc_iso(e.watched_at),
                        json.dumps(e.counts),
                        e.origin,
                        _utc_iso(e.sent_at),
                    ),
                )
                self._conn.executemany(
                    "INSERT INTO trakt_sent_tokens (sent_id, token) VALUES (?, ?)",
                    [(cur.lastrowid, t) for t in sorted(e.tokens)],
                )

    def relabel_origin(self, sent_id: int, origin: str) -> None:
        with self._repo.transaction():
            self._conn.execute("UPDATE trakt_sent SET origin = ? WHERE id = ?", (origin, sent_id))

    def update_counts(self, sent_id: int, counts: dict[str, int | str]) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "UPDATE trakt_sent SET counts = ? WHERE id = ?", (json.dumps(counts), sent_id)
            )

    def record_run(
        self,
        account_id: int,
        ok: bool,
        sent_movies: int,
        sent_episodes: int,
        skipped: str,
        error: str | None,
    ) -> None:
        with self._repo.transaction():
            self._conn.execute(
                "INSERT INTO trakt_runs "
                "(account_id, started_at, ok, sent_movies, sent_episodes, skipped, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    account_id,
                    _utc_iso(datetime.now(UTC)),
                    int(ok),
                    sent_movies,
                    sent_episodes,
                    skipped,
                    error,
                ),
            )
            self._conn.execute(
                "DELETE FROM trakt_runs WHERE account_id = ? AND id NOT IN "
                "(SELECT id FROM trakt_runs WHERE account_id = ? ORDER BY id DESC LIMIT ?)",
                (account_id, account_id, MAX_RUNS),
            )

    def last_runs(self, account_id: int, limit: int = 10) -> list[dict[str, Any]]:
        with self._repo.lock:
            rows = self._conn.execute(
                "SELECT * FROM trakt_runs WHERE account_id = ? ORDER BY id DESC LIMIT ?",
                (account_id, limit),
            ).fetchall()
            return [{**dict(r), "ok": bool(r["ok"])} for r in rows]

    def source_people(self) -> list[int]:
        """Selected people ids; an empty selection means all household people."""
        with self._repo.lock:
            people = PeopleService(self._repo)
            existing = {p.id for p in people.list()}
            stored = self._repo.kv_get(SOURCE_PEOPLE_KEY, [])
            selected = [pid for pid in stored if pid in existing]
            if selected:
                return selected
            return [p.id for p in people.list() if p.household]

    def set_source_people(self, ids: list[int]) -> None:
        self._repo.kv_set(SOURCE_PEOPLE_KEY, list(dict.fromkeys(ids)))


class TokenKeeper:
    def __init__(
        self,
        store: TraktStore,
        client: TraktClient,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._client = client
        self._now = now
        self._locks: dict[int, asyncio.Lock] = {}

    async def fresh(self, account: TraktAccount, force: bool = False) -> Tokens:
        """Valid tokens; `force` refreshes even unexpired ones (after a 401)."""
        lock = self._locks.setdefault(account.id, asyncio.Lock())
        async with lock:
            current = self._store.get_account(account.id)
            tokens = current.tokens if current else account.tokens
            if not force and self._now() < tokens.expires_at - REFRESH_MARGIN:
                return tokens
            renewed = await self._client.refresh(tokens)
            self._store.save_tokens(account.id, renewed)
            return renewed
