"""Trakt sync runner: plans each Trakt account, POSTs the plan, records the ledger.

Per account: plan, then (only when there is something to send) get fresh tokens
and POST in chunks of `CHUNK_SIZE`. Each chunk Trakt accepts is written to the
ledger at once, in its own transaction, so a later failure or a cancellation
never resends it. A 401/403 forces one token refresh and one retry of the chunk.
Holds and count updates are written with the run record. On a Trakt or network
error the holds and every count update that does not belong to a title left
unsent are still written (a mirror absorbed in a failed run stays absorbed), the
run is recorded with the error kind and status (never tokens or bodies) and the
counts actually sent, and the next account runs. Any other error is logged and
recorded as `internal:None`.

Reading the source data and planning are CPU-bound; they run in a worker thread
(`asyncio.to_thread`), which is safe because every repo read holds the repo's lock.

The backlog (titles older than the account's baseline) is never sent by `run()`.
`preview_backlog()` lists it, minus what Trakt already has, and `send_backlog()`
sends what the user kept. Both are explicit user actions, so they work on a
disabled account too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from divanarr.config import Settings
from divanarr.db import Repo
from divanarr.models import ExternalIds, Play, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens, TraktClient, TraktError
from divanarr.trakt.planner import (
    EXCLUDED,
    TRACEARR_PREFIX,
    Candidate,
    Plan,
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


def encode_skipped(skipped: list[tuple[str, str]]) -> str:
    """The stored form of a run's skips: the real total, a count per reason, and the first few."""
    by_reason: dict[str, int] = {}
    for _, reason in skipped:
        by_reason[reason] = by_reason.get(reason, 0) + 1
    return json.dumps({
        "total": len(skipped),
        "by_reason": by_reason,
        "items": [list(pair) for pair in skipped[:MAX_STORED_SKIPPED]],
    })


def decode_skipped(raw: str | None) -> tuple[int, dict[str, int], list[list[str]]]:
    """(total, count per reason, stored items); also reads the old form, a plain list of pairs."""
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return 0, {}, []
    if isinstance(data, dict):
        items = [p for p in data.get("items") or [] if isinstance(p, list) and len(p) == 2]
        by_reason = {str(k): int(v) for k, v in (data.get("by_reason") or {}).items()
                     if isinstance(v, int)}
        total = data.get("total")
        return (total if isinstance(total, int) else sum(by_reason.values())), by_reason, items
    if not isinstance(data, list):
        return 0, {}, []
    items = [p for p in data if isinstance(p, list) and len(p) == 2]
    by_reason = {}
    for _, reason in items:
        by_reason[str(reason)] = by_reason.get(str(reason), 0) + 1
    return len(items), by_reason, items
INTERNAL_ERROR = "internal:None"
RECONNECT = "reconnect"  # an account without tokens: nothing was tried


@dataclass
class AccountResult:
    ok: bool
    sent_movies: int
    sent_episodes: int
    skipped: list[tuple[str, str]]
    error: str | None


def ledger_entry(cand: Candidate, origin: str, sent_at: datetime) -> SentEntry:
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


def backlog_key(cand: Candidate) -> frozenset[str]:
    """The key the backlog preview hands out and `send_backlog` excludes by.

    The title's id tokens; an episode adds an `s{S}e{E}` token, since its tokens
    are the show's.
    """
    if cand.kind == "episode":
        return cand.tokens | {f"s{cand.season}e{cand.episode}"}
    return cand.tokens


def _matches_any(cand: Candidate, keys: set[frozenset[str]]) -> bool:
    """Whether a `backlog_key` in `keys` names the candidate.

    A shared id token, and for an episode the key also carries its S/E.
    """
    marks = backlog_key(cand) - cand.tokens
    return any(cand.tokens & key and marks <= key for key in keys)


def _ids_tokens(ids: Any, namespace: Literal["movie", "show"]) -> frozenset[str]:
    if not isinstance(ids, dict):
        return frozenset()
    return ExternalIds(tmdb=ids.get("tmdb"), imdb=ids.get("imdb"), tvdb=ids.get("tvdb")).tokens(
        namespace
    )


def _on_trakt(
    movies: list[dict[str, Any]], shows: list[dict[str, Any]]
) -> Callable[[Candidate], bool]:
    """A test for "Trakt already has this", from the `/sync/watched` lists.

    Movies match by any id; episodes by any show id, season and episode number.
    """
    movie_tokens: set[str] = set()
    for row in movies:
        movie = row.get("movie") if isinstance(row, dict) else None
        if isinstance(movie, dict):
            movie_tokens |= _ids_tokens(movie.get("ids"), "movie")
    episode_keys: set[tuple[str, int, int]] = set()
    for row in shows:
        if not isinstance(row, dict) or not isinstance(row.get("show"), dict):
            continue
        show_tokens = _ids_tokens(row["show"].get("ids"), "show")
        seasons = row.get("seasons")
        for season in seasons if isinstance(seasons, list) else []:
            if not isinstance(season, dict) or not isinstance(season.get("number"), int):
                continue
            episodes = season.get("episodes")
            for ep in episodes if isinstance(episodes, list) else []:
                number = ep.get("number") if isinstance(ep, dict) else None
                if isinstance(number, int):
                    episode_keys |= {(t, season["number"], number) for t in show_tokens}

    def has(cand: Candidate) -> bool:
        if cand.kind == "movie":
            return bool(cand.tokens & movie_tokens)
        return any((t, cand.season, cand.episode) in episode_keys for t in cand.tokens)

    return has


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
            # An account without tokens waits for a reconnect; it has nothing to send with.
            accounts = [a for a in accounts if not a.needs_reconnect]
            if not accounts:
                return {}
            facts, plays, account_sources = await asyncio.to_thread(self._source_data)
            results: dict[int, AccountResult] = {}
            for account in accounts:
                sent: list[Candidate] = []  # filled as chunks commit, kept on any error
                try:
                    results[account.id] = await self._sync_account(
                        account, facts, plays, account_sources, sent
                    )
                except Exception:
                    # Tracebacks carry no secrets: TraktError holds only kind and status.
                    logger.exception("Trakt sync for account %s failed", account.id)
                    results[account.id] = self._finish(account.id, sent, [], INTERNAL_ERROR)
            return results

    def _source_data(self) -> tuple[list[WatchFact], list[Play], dict[str, str]]:
        return source_data(self._repo, self._store, self._people)

    async def _sync_account(
        self,
        account: TraktAccount,
        facts: list[WatchFact],
        plays: list[Play],
        account_sources: dict[str, str],
        sent: list[Candidate],
    ) -> AccountResult:
        now = self._now()
        plan = await asyncio.to_thread(
            self._plan, account, facts, plays, account_sources, now, "auto"
        )
        not_found: list[tuple[str, str]] = []

        def commit(chunk: list[Candidate]) -> None:
            self._store.record_sent(account.id, [ledger_entry(c, "sync", now) for c in chunk])

        try:
            await self._send_chunks(account, plan.send, commit, sent, not_found)
        except (TraktError, httpx.HTTPError) as exc:
            # The update of a title left unsent waits, so the next run sends it;
            # every other update (a mirror absorbed, a blocked title) is kept.
            accepted = {id(c) for c in sent}
            unsent = {
                c.ledger_id for c in plan.send if id(c) not in accepted and c.ledger_id is not None
            }
            with self._repo.transaction():
                self._record_plan(account.id, plan, now, skip=unsent)
                return self._failed(account.id, sent, not_found, exc)

        with self._repo.transaction():
            self._record_plan(account.id, plan, now, skip=set())
            return self._finish(account.id, sent, plan.skipped + not_found, None)

    def _record_plan(self, account_id: int, plan: Plan, now: datetime, skip: set[int]) -> None:
        """Write the plan's holds and its count updates, except those of `skip`."""
        if plan.hold:
            self._store.record_sent(
                account_id, [ledger_entry(c, "baseline", now) for c in plan.hold]
            )
        for sent_id, counts in plan.count_updates:
            if sent_id not in skip:
                self._store.update_counts(sent_id, counts)

    def _plan(
        self,
        account: TraktAccount,
        facts: list[WatchFact],
        plays: list[Play],
        account_sources: dict[str, str],
        now: datetime,
        mode: Literal["auto", "backlog"],
    ) -> Plan:
        """Plan one account. Blocking: call it through `asyncio.to_thread`."""
        return plan_account(
            account,
            facts,
            plays,
            account_sources,
            self._store.rules(account.id),
            self._store.sent_for(account.id),
            timedelta(hours=self._settings.mirror_window_hours),
            now,
            mode,
        )

    def _backlog_account(self, account_id: int) -> TraktAccount:
        account = self._store.get_account(account_id)
        if account is None:
            raise LookupError(f"Trakt account {account_id} not found")
        return account

    async def _backlog_plan(self, account: TraktAccount, now: datetime) -> Plan:
        def build() -> Plan:
            facts, plays, account_sources = self._source_data()
            return self._plan(account, facts, plays, account_sources, now, "backlog")

        return await asyncio.to_thread(build)

    async def preview_backlog(self, account_id: int) -> list[Candidate]:
        """The backlog to propose, oldest first. Never POSTs.

        Titles Trakt already has are dropped and recorded in the ledger as
        `origin="trakt"`, so they are never proposed again. They are found in
        the whole watched lists, not in a dated history window: Trakt dates a
        "watched on release" mark at the release date. A Trakt error is raised
        (for the UI to show) and nothing is written.
        """
        async with self._lock:
            account = self._backlog_account(account_id)
            now = self._now()
            plan = await self._backlog_plan(account, now)
            if not plan.send:
                return []
            tokens = await self._keeper.fresh(account)
            movies = await self._client.watched(tokens, "movies")
            shows = await self._client.watched(tokens, "shows")
            on_trakt = _on_trakt(movies, shows)
            keep: list[Candidate] = []
            with self._repo.transaction():
                for cand in plan.send:
                    if not on_trakt(cand):
                        keep.append(cand)
                    elif cand.ledger_id is not None:
                        self._store.relabel_origin(cand.ledger_id, "trakt")
                    else:
                        self._store.record_sent(account.id, [ledger_entry(cand, "trakt", now)])
            return sorted(keep, key=lambda c: c.watched_at)

    async def send_backlog(
        self,
        account_id: int,
        previewed: set[frozenset[str]],
        exclude: set[frozenset[str]],
    ) -> AccountResult:
        """Send the previewed backlog titles the user kept.

        `previewed` and `exclude` hold `backlog_key`s. A title the user never saw
        (it matches neither) is left alone for the next preview. Accepted chunks
        are committed as in `run()`. Only when the whole send succeeded are the
        excluded titles recorded (flagged `_excluded`) and, when no unseen title
        is left, the backlog marked done; otherwise it stays pending and the
        error is recorded.
        """
        async with self._lock:
            account = self._backlog_account(account_id)
            if account.needs_reconnect:
                # Nothing to send with: no run is recorded, the backlog stays pending.
                return AccountResult(False, 0, 0, [], RECONNECT)
            sent: list[Candidate] = []  # filled as chunks commit, kept on any error
            try:
                return await self._send_backlog(account, previewed, exclude, sent)
            except Exception:
                logger.exception("Trakt backlog send for account %s failed", account.id)
                return self._finish(account.id, sent, [], INTERNAL_ERROR)

    async def _send_backlog(
        self,
        account: TraktAccount,
        previewed: set[frozenset[str]],
        exclude: set[frozenset[str]],
        sent: list[Candidate],
    ) -> AccountResult:
        now = self._now()
        plan = await self._backlog_plan(account, now)
        to_send: list[Candidate] = []
        excluded: list[Candidate] = []
        unseen = 0
        for cand in plan.send:
            if _matches_any(cand, exclude):
                excluded.append(cand)
            elif _matches_any(cand, previewed):
                to_send.append(cand)
            else:
                unseen += 1
        not_found: list[tuple[str, str]] = []

        def commit(chunk: list[Candidate]) -> None:
            for c in chunk:
                if c.ledger_id is not None:
                    self._store.relabel_origin(c.ledger_id, "backlog")
                else:
                    self._store.record_sent(account.id, [ledger_entry(c, "backlog", now)])

        try:
            await self._send_chunks(account, to_send, commit, sent, not_found)
        except (TraktError, httpx.HTTPError) as exc:
            return self._failed(account.id, sent, not_found, exc)

        with self._repo.transaction():
            for c in excluded:
                counts = {**c.counts, EXCLUDED: 1}
                if c.ledger_id is not None:
                    self._store.update_counts(c.ledger_id, counts)
                else:
                    entry = replace(ledger_entry(c, "backlog", now), counts=counts)
                    self._store.record_sent(account.id, [entry])
            if not unseen:
                self._store.set_backlog_state(account.id, "done")
            return self._finish(account.id, sent, plan.skipped + not_found, None)

    async def _send_chunks(
        self,
        account: TraktAccount,
        cands: list[Candidate],
        commit: Callable[[list[Candidate]], None],
        sent: list[Candidate],
        not_found: list[tuple[str, str]],
    ) -> None:
        """POST `cands` in chunks; `commit` records each accepted chunk at once.

        Fresh tokens are fetched only when there is something to send. Accepted
        chunks go into `sent` (and Trakt's misses into `not_found`) as they
        commit, so the caller still has them when a later chunk raises.
        """
        if not cands:
            return
        tokens = await self._keeper.fresh(account)
        for chunk in _chunks(cands, CHUNK_SIZE):
            tokens, response = await self._post(account, tokens, chunk)
            keys = _not_found_keys(response)
            # Accepted by Trakt: commit this chunk now, so a later failure
            # or a cancellation never makes the next run send it again.
            with self._repo.transaction():
                commit(chunk)
            sent.extend(chunk)
            not_found.extend((_name(c), NOT_FOUND) for c in chunk if _is_not_found(c, keys))

    def _failed(
        self,
        account_id: int,
        sent: list[Candidate],
        not_found: list[tuple[str, str]],
        exc: TraktError | httpx.HTTPError,
    ) -> AccountResult:
        error = f"{exc.kind}:{exc.status}" if isinstance(exc, TraktError) else "network:None"
        logger.warning("Trakt sync for account %s failed: %s", account_id, error)
        return self._finish(account_id, sent, not_found, error)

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
            encode_skipped(skipped),
            error,
        )
        return AccountResult(error is None, sent_movies, sent_episodes, skipped, error)
