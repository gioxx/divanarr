from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from divanarr.db import Repo, parse_utc, utc_iso
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient, TraktError
from divanarr.trakt.planner import INITIAL_DEFAULTS, Defaults

if TYPE_CHECKING:  # the titles module is catalog logic; only its row type is needed
    from divanarr.trakt.titles import RuleTitle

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
    # Outcome for a title with no explicit rule (migration 4).
    default_movie_send: bool = INITIAL_DEFAULTS.movie
    default_show_send: bool = INITIAL_DEFAULTS.show

    @property
    def defaults(self) -> Defaults:
        return Defaults(movie=self.default_movie_send, show=self.default_show_send)

    @property
    def needs_reconnect(self) -> bool:
        """No usable tokens (a restored backup holds none): only the device flow fixes it."""
        return not (self.tokens.access_token and self.tokens.refresh_token)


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
    parsed = parse_utc(value)
    if parsed is None:
        raise ValueError("missing timestamp")
    return parsed


class TraktStore:
    def __init__(self, repo: Repo) -> None:
        self.rebind(repo)

    def rebind(self, repo: Repo) -> None:
        """Point at a new repo (after the database file was replaced)."""
        self._repo = repo
        self._conn = repo.conn

    def _account(self, row: Any) -> TraktAccount:
        return TraktAccount(
            id=row["id"],
            username=row["username"],
            tokens=Tokens(row["access_token"], row["refresh_token"], _require(row["expires_at"])),
            enabled=bool(row["enabled"]),
            baseline_at=_require(row["baseline_at"]),
            backlog_state=row["backlog_state"],
            default_movie_send=bool(row["default_movie_send"]),
            default_show_send=bool(row["default_show_send"]),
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
                    (tokens.access_token, tokens.refresh_token, utc_iso(tokens.expires_at), row["id"]),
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
                    utc_iso(tokens.expires_at),
                    utc_iso(baseline_at),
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
                (tokens.access_token, tokens.refresh_token, utc_iso(tokens.expires_at), account_id),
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
                (utc_iso(baseline_at), account_id),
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
                (utc_iso(baseline_at),),
            )

    def clear_all_tokens(self) -> None:
        """Forget every account's tokens: each one then needs reconnecting."""
        with self._repo.transaction():
            self._conn.execute("UPDATE trakt_accounts SET access_token = '', refresh_token = ''")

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

    def set_default(
        self,
        account_id: int,
        kind: Literal["movie", "show"],
        send: bool,
        known: Iterable[RuleTitle],
    ) -> None:
        """Store the account default for `kind`, keeping every known title as it was.

        When the value changes, each title of `kind` in `known` with no explicit rule
        for the account gets one with the old default, in the same transaction, so
        only titles that appear later follow the new default.
        """
        columns = {"movie": "default_movie_send", "show": "default_show_send"}
        if kind not in columns:
            raise ValueError(f"unknown kind: {kind!r}")
        column = columns[kind]
        with self._repo.transaction():
            row = self._conn.execute(
                f"SELECT {column} FROM trakt_accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if row is None:
                raise LookupError(f"Trakt account {account_id} not found")
            old = bool(row[0])
            if old == send:
                return
            ruled = {
                r["token"]
                for r in self._conn.execute(
                    "SELECT token FROM trakt_rules WHERE account_id = ? AND kind = ?",
                    (account_id, kind),
                )
            }
            for title in known:
                if title.kind != kind or not title.tokens or title.tokens & ruled:
                    continue
                self.set_rule(account_id, kind, title.tokens, old)
                ruled |= title.tokens
            self._conn.execute(
                f"UPDATE trakt_accounts SET {column} = ? WHERE id = ?", (int(send), account_id)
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
                        utc_iso(e.watched_at),
                        json.dumps(e.counts),
                        e.origin,
                        utc_iso(e.sent_at),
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
                    utc_iso(datetime.now(UTC)),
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
            current = self._store.get_account(account.id) or account
            if current.needs_reconnect:
                raise TraktError("auth")
            tokens = current.tokens
            if not force and self._now() < tokens.expires_at - REFRESH_MARGIN:
                return tokens
            renewed = await self._client.refresh(tokens)
            self._store.save_tokens(account.id, renewed)
            return renewed
