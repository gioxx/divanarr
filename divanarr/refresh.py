from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from divanarr.db import Repo
from divanarr.keys import TitleIndex
from divanarr.library import LibraryItem
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact
from divanarr.people import PeopleService
from divanarr.sources import Source

logger = logging.getLogger("divanarr.refresh")

ERROR_MAX_LENGTH = 500
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"]+")


def safe_error(exc: BaseException) -> str:
    """The error text stored for the pages: never an upstream URL (it maps the LAN).

    HTTP errors become their status code or transport failure; the full message,
    which carries the URL but no keys (they travel in headers), stays in the log.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return _URL_RE.sub("<url>", str(exc))[:ERROR_MAX_LENGTH]
FALLBACK_RUN_NAME = "tracearr-seasons"
PLAYS_RUN_NAME = "tracearr-plays"
PLAYS_OVERLAP = timedelta(days=2)


@dataclass
class RefreshReport:
    started_at: datetime
    finished_at: datetime
    per_source: dict[str, tuple[bool, str | None, int]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Refresher:
    def __init__(
        self,
        repo: Repo,
        people: PeopleService,
        sources: list[Source],
        on_done: Callable[[], None],
    ) -> None:
        self._repo = repo
        self._people = people
        self._sources = sources
        self._on_done = on_done
        self._lock = asyncio.Lock()
        self._last_report: RefreshReport | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked()

    @contextlib.asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Wait for any running refresh, then block new ones until the block exits."""
        async with self._lock:
            yield

    def rebind(self, repo: Repo, people: PeopleService) -> None:
        """Point at a new repo (after the database file was replaced)."""
        self._repo = repo
        self._people = people

    async def run(self) -> RefreshReport:
        if self._lock.locked():
            async with self._lock:
                if self._last_report is not None:
                    return self._last_report
        async with self._lock:
            report = await self._run_once()
            self._last_report = report
            return report

    async def loop(self, minutes: int) -> None:
        while True:
            try:
                await self.run()
            except Exception:
                logger.exception("refresh run failed")
            await asyncio.sleep(minutes * 60)

    async def _run_once(self) -> RefreshReport:
        started = _now()
        for source in self._sources:
            reset = getattr(source, "reset_cache", None)
            if reset is not None:
                reset()
        per_source: dict[str, tuple[bool, str | None, int]] = {}
        accounts_ok: dict[str, list[SourceAccount]] = {}
        for source in self._sources:
            accounts = await self._refresh_source(source, per_source)
            if accounts is not None:
                accounts_ok[source.name] = accounts
        self._people.sync_new_accounts()
        for source in self._sources:
            if hasattr(source, "watched_shows") and source.name in accounts_ok:
                await self._tracearr_steps(source, accounts_ok[source.name])
        try:
            self._on_done()
        except Exception:
            logger.exception("on_done callback failed")
        return RefreshReport(started, _now(), per_source)

    async def _refresh_source(
        self,
        source: Source,
        per_source: dict[str, tuple[bool, str | None, int]],
    ) -> list[SourceAccount] | None:
        started = _now()
        try:
            accounts = await source.accounts()
            facts: dict[str, list[WatchFact]] = {}
            for account in accounts:
                facts[account.id] = await source.watched(account)
            seasons = await source.seasons()
            total = sum(len(v) for v in facts.values())
            inventory = await self._read_inventory(source, total)
            # One transaction, no awaits inside: readers see all of it or none of it.
            with self._repo.transaction():
                self._repo.upsert_accounts(accounts, started)
                for account_id, account_facts in facts.items():
                    self._repo.replace_facts(account_id, account_facts)
                self._repo.replace_seasons(source.name, seasons)
                if inventory is not None:
                    self._repo.replace_library(source.name, inventory, started)
                self._repo.record_run(source.name, started, _now(), True, None, total)
        except Exception as exc:
            logger.exception("source %s failed", source.name)
            error = safe_error(exc)
            self._repo.record_run(source.name, started, _now(), False, error, 0)
            per_source[source.name] = (False, error, 0)
            return None
        per_source[source.name] = (True, None, total)
        return accounts

    async def _read_inventory(self, source: Source, total: int) -> list[LibraryItem] | None:
        """The source's inventory, or None to keep the stored one. Never fails the facts."""
        library = getattr(source, "library", None)
        if library is None:
            return None
        try:
            inventory = await library()
        except Exception:
            logger.warning(
                "source %s: inventory read failed, keeping the previous one",
                source.name,
                exc_info=True,
            )
            return None
        if not inventory and total > 0:
            logger.warning(
                "source %s: inventory came back empty while %d facts did not, "
                "keeping the previous one",
                source.name,
                total,
            )
            return None
        return inventory

    async def _tracearr_steps(self, source, accounts: list[SourceAccount]) -> None:
        candidates: dict[str, tuple[ExternalIds, str]] = {}
        started = _now()
        try:
            for account in accounts:
                for media_id, ids, title in await source.watched_shows(account):
                    candidates.setdefault(media_id, (ids, title))
        except Exception as exc:
            logger.exception("tracearr show listing failed")
            error = safe_error(exc)
            self._repo.record_run(FALLBACK_RUN_NAME, started, _now(), False, error, 0)
            if hasattr(source, "plays"):
                self._repo.record_run(PLAYS_RUN_NAME, started, _now(), False, error, 0)
            return
        await self._tracearr_fallback(source, candidates)
        if hasattr(source, "plays"):
            await self._tracearr_plays(source, candidates)

    async def _tracearr_plays(
        self, source, candidates: dict[str, tuple[ExternalIds, str]]
    ) -> None:
        started = _now()
        try:
            latest = self._repo.latest_play_started_at()
            since = None if latest is None else latest - PLAYS_OVERLAP
            show_ids = {media_id: ids for media_id, (ids, _) in candidates.items()}
            plays = await source.plays(since, show_ids)
            with self._repo.transaction():
                self._repo.upsert_plays(plays)
                self._repo.record_run(PLAYS_RUN_NAME, started, _now(), True, None, len(plays))
        except Exception as exc:
            logger.exception("tracearr plays failed")
            self._repo.record_run(
                PLAYS_RUN_NAME, started, _now(), False, safe_error(exc), 0
            )

    async def _tracearr_fallback(
        self, source, candidates: dict[str, tuple[ExternalIds, str]]
    ) -> None:
        started = _now()
        try:
            direct: list[SeasonInfo] = [
                s for s in self._repo.all_seasons() if s.source != "tracearr"
            ]
            index = TitleIndex()
            for season in direct:
                index.add(season.show_ids, "show")
            for ids, _ in candidates.values():
                index.add(ids, "show")
            index.freeze()
            known = {index.title_id(s.show_ids, "show") for s in direct}
            known.discard(None)
            fallback: list[SeasonInfo] = []
            for media_id, (ids, title) in candidates.items():
                if index.title_id(ids, "show") in known:
                    continue
                fallback.extend(await source.show_seasons(media_id, ids, title))
            with self._repo.transaction():
                self._repo.replace_seasons("tracearr", fallback)
                self._repo.record_run(
                    FALLBACK_RUN_NAME, started, _now(), True, None, len(fallback)
                )
        except Exception as exc:
            logger.exception("tracearr season fallback failed")
            self._repo.record_run(
                FALLBACK_RUN_NAME, started, _now(), False, safe_error(exc), 0
            )
