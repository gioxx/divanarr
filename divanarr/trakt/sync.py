"""Trakt sync runner: plans each Trakt account, POSTs the plan, records the ledger.

Per account: plan, then (only when there is something to send) get fresh tokens
and POST in chunks of `CHUNK_SIZE`. Each chunk Trakt accepts is written to the
ledger at once, in its own transaction, so a later failure or a cancellation
never resends it. A 401/403 forces one token refresh and one retry of the chunk.
Holds and count updates are written, with the run record, only when every chunk
succeeded; otherwise they wait for the next successful run. On a Trakt or
network error the run is recorded with the error kind and status (never tokens
or bodies) and the counts actually sent, and the next account runs. Any other
error is logged and recorded as `internal:None`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from divanarr.config import Settings
from divanarr.db import Repo
from divanarr.models import Play, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient, TraktError
from divanarr.trakt.planner import (
    TRACEARR_PREFIX,
    Candidate,
    display_name,
    ids_json,
    payload,
    plan_account,
)
from divanarr.trakt.store import SentEntry, TokenKeeper, TraktAccount, TraktStore

logger = logging.getLogger("divanarr.trakt.sync")

CHUNK_SIZE = 100
MAX_STORED_SKIPPED = 50
NOT_FOUND = "not_found"
INTERNAL_ERROR = "internal:None"


@dataclass
class AccountResult:
    ok: bool
    sent_movies: int
    sent_episodes: int
    skipped: list[tuple[str, str]]
    error: str | None


def _ledger_entry(cand: Candidate, origin: str, sent_at: datetime) -> SentEntry:
    return SentEntry(
        id=None,
        kind=cand.kind,
        tokens=cand.tokens,
        season=cand.season,
        episode=cand.episode,
        watched_at=cand.watched_at,
        counts=dict(cand.counts),
        origin=origin,
        sent_at=sent_at,
    )


def _id_keys(ids: Any) -> set[tuple[str, str]]:
    if not isinstance(ids, dict):
        return set()
    return {(str(k), str(v).lower()) for k, v in ids.items() if v is not None}


def _not_found_keys(response: Any) -> dict[str, set[tuple[str, str]]]:
    """Ids Trakt reported as not found, per section (`movies`, `shows`)."""
    found: dict[str, set[tuple[str, str]]] = {"movies": set(), "shows": set()}
    section = response.get(NOT_FOUND) if isinstance(response, dict) else None
    if not isinstance(section, dict):
        return found
    for name, keys in found.items():
        items = section.get(name)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                keys |= _id_keys(item.get("ids"))
    return found


def _is_not_found(cand: Candidate, keys: dict[str, set[tuple[str, str]]]) -> bool:
    section = "movies" if cand.kind == "movie" else "shows"
    return bool(_id_keys(ids_json(cand.ids)) & keys[section])


def _name(cand: Candidate) -> str:
    return display_name(cand.kind, cand.title, cand.show_title, cand.season, cand.episode)


def _chunks(items: list[Candidate], size: int) -> Iterable[list[Candidate]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def source_data(
    repo: Repo, store: TraktStore, people: PeopleService
) -> tuple[list[WatchFact], list[Play], dict[str, str]]:
    """Facts and plays of the source people's accounts, with each account's family."""
    selected = set(store.source_people())
    account_sources = {
        a.id: a.source
        for person in people.list()
        if person.id in selected
        for a in person.accounts
    }
    facts = [f for f in repo.all_facts() if f.account_id in account_sources]
    plays = [
        p for p in repo.all_plays() if TRACEARR_PREFIX + p.tracearr_user_id in account_sources
    ]
    return facts, plays, account_sources


class TraktSyncer:
    def __init__(
        self,
        repo: Repo,
        store: TraktStore,
        keeper: TokenKeeper,
        client: TraktClient,
        people: PeopleService,
        settings: Settings,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._store = store
        self._keeper = keeper
        self._client = client
        self._people = people
        self._settings = settings
        self._now = now
        # One run at a time; this also keeps the client's POST spacing in order.
        self._lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Wait for any running sync, then block new ones until the block exits."""
        async with self._lock:
            yield

    def rebind(self, repo: Repo, people: PeopleService) -> None:
        """Point at a new repo (after the database file was replaced).

        The store is rebound too; the token keeper shares it, so it follows.
        Call it inside `paused()`, so no run sees the old, closed connection.
        """
        self._repo = repo
        self._people = people
        self._store.rebind(repo)

    async def run(self, account_id: int | None = None) -> dict[int, AccountResult]:
        async with self._lock:
            if account_id is None:
                accounts = [a for a in self._store.list_accounts() if a.enabled]
            else:
                account = self._store.get_account(account_id)
                accounts = [account] if account is not None else []
            if not accounts:
                return {}
            facts, plays, account_sources = self._source_data()
            results: dict[int, AccountResult] = {}
            for account in accounts:
                try:
                    results[account.id] = await self._sync_account(
                        account, facts, plays, account_sources
                    )
                except Exception:
                    # Tracebacks carry no secrets: TraktError holds only kind and status.
                    logger.exception("Trakt sync for account %s failed", account.id)
                    results[account.id] = self._finish(account.id, [], [], INTERNAL_ERROR)
            return results

    def _source_data(self) -> tuple[list[WatchFact], list[Play], dict[str, str]]:
        return source_data(self._repo, self._store, self._people)

    async def _sync_account(
        self,
        account: TraktAccount,
        facts: list[WatchFact],
        plays: list[Play],
        account_sources: dict[str, str],
    ) -> AccountResult:
        now = self._now()
        plan = plan_account(
            account,
            facts,
            plays,
            account_sources,
            self._store.rules(account.id),
            self._store.sent_for(account.id),
            timedelta(hours=self._settings.mirror_window_hours),
            now,
            "auto",
        )
        sent: list[Candidate] = []
        not_found: list[tuple[str, str]] = []
        if plan.send:
            try:
                tokens = await self._keeper.fresh(account)
                for chunk in _chunks(plan.send, CHUNK_SIZE):
                    tokens, response = await self._post(account, tokens, chunk)
                    keys = _not_found_keys(response)
                    # Accepted by Trakt: commit this chunk now, so a later failure
                    # or a cancellation never makes the next run send it again.
                    with self._repo.transaction():
                        self._store.record_sent(
                            account.id, [_ledger_entry(c, "sync", now) for c in chunk]
                        )
                    sent.extend(chunk)
                    not_found.extend(
                        (_name(c), NOT_FOUND) for c in chunk if _is_not_found(c, keys)
                    )
            except (TraktError, httpx.HTTPError) as exc:
                error = (
                    f"{exc.kind}:{exc.status}" if isinstance(exc, TraktError) else "network:None"
                )
                logger.warning("Trakt sync for account %s failed: %s", account.id, error)
                return self._finish(account.id, sent, not_found, error)

        with self._repo.transaction():
            if plan.hold:
                self._store.record_sent(
                    account.id, [_ledger_entry(c, "baseline", now) for c in plan.hold]
                )
            for sent_id, counts in plan.count_updates:
                self._store.update_counts(sent_id, counts)
            return self._finish(account.id, sent, plan.skipped + not_found, None)

    async def _post(
        self, account: TraktAccount, tokens: Tokens, chunk: list[Candidate]
    ) -> tuple[Tokens, Any]:
        """POST one chunk; after a 401/403, refresh the tokens and retry once."""
        body = payload(chunk)
        try:
            return tokens, await self._client.add_history(tokens, body)
        except TraktError as exc:
            if exc.kind != "auth":
                raise
        tokens = await self._keeper.fresh(account, force=True)
        return tokens, await self._client.add_history(tokens, body)

    def _finish(
        self,
        account_id: int,
        sent: list[Candidate],
        skipped: list[tuple[str, str]],
        error: str | None,
    ) -> AccountResult:
        """Record the run; the counts are those Trakt actually accepted."""
        sent_movies = sum(1 for c in sent if c.kind == "movie")
        sent_episodes = len(sent) - sent_movies
        self._store.record_run(
            account_id,
            error is None,
            sent_movies,
            sent_episodes,
            json.dumps(skipped[:MAX_STORED_SKIPPED]),
            error,
        )
        return AccountResult(error is None, sent_movies, sent_episodes, skipped, error)
