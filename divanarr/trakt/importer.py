"""Import a trakt-multi-scrobbler backup ZIP.

Brings over the Trakt accounts with their tokens, the per-title rules, the
selected Jellyfin users (as source people) and the point each account had
already synced to. What the old app already sent is recorded in the ledger
(origin `import`) without any POST, so Trakt never receives it twice.

Everything is parsed, and Jellyfin is asked about item ids, before a single
store transaction writes it all: a failure leaves the database untouched.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import sqlite3
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx

from divanarr.db import Repo
from divanarr.models import ExternalIds, MediaKind, WatchFact
from divanarr.people import PeopleService
from divanarr.trakt.client import Tokens
from divanarr.trakt.planner import Candidate, plan_account
from divanarr.trakt.store import SentEntry, TraktStore
from divanarr.trakt.sync import ledger_entry, source_data

if TYPE_CHECKING:
    from divanarr.sources.jellyfin import JellyfinSource

logger = logging.getLogger("divanarr.trakt.importer")

MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # the same cap as a Divanarr restore
CHUNK = 1024 * 1024
ACCOUNTS_MEMBER = "trakt_accounts.json"
DB_MEMBER = "trakt_sync.db"
JELLYFIN_MEMBER = "jellyfin_state.json"
JELLYFIN_PREFIX = "jellyfin:"
JELLYFIN = "jellyfin"
ORIGIN = "import"
PROVIDERS = ("tmdb", "imdb", "tvdb")
JELLYFIN_ITEM_RE = re.compile(r"[0-9a-f]{32}")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NO_BASELINE = datetime.min.replace(tzinfo=UTC)
# Bounds on reading the old app's database, which is untrusted input.
MAX_ROWS = 500_000  # per table; more is refused, never silently cut
PROGRESS_INTERVAL = 1000  # SQLite VM steps between progress checks
QUERY_BUDGET_STEPS = 200_000  # checks allowed in all (about 200M VM steps)


# An i18n key under trakt.import.warning, with its format params.
Warning = tuple[str, dict[str, Any]]


class TraktImportError(ValueError):
    """A backup that cannot be imported; the message is an i18n key, never a secret."""


@dataclass
class ImportSummary:
    accounts: list[str]
    rules_mapped: int
    rules_unmapped: list[str]
    source_people: list[str]  # selected names; empty means every household person
    seeded: dict[str, int]
    warnings: list[Warning] = field(default_factory=list)


@dataclass
class _OldAccount:
    username: str
    tokens: Tokens
    enabled: bool
    last_synced: datetime | None


@dataclass
class _OldBackup:
    accounts: list[_OldAccount]
    rules: list[tuple[str, str, bool]]  # (username, item key, send)
    selected_users: list[str] | None  # None: every Jellyfin user was selected
    warnings: list[Warning]


def _read_member(archive: zipfile.ZipFile, name: str) -> bytes | None:
    """One member by exact name, capped; never extracted to a path."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_UPLOAD_BYTES:
        raise TraktImportError("trakt.import.error.too_large")
    out = bytearray()
    with archive.open(info) as source:
        while chunk := source.read(CHUNK):
            out.extend(chunk)
            if len(out) > MAX_UPLOAD_BYTES:
                raise TraktImportError("trakt.import.error.too_large")
    return bytes(out)


def _members(zip_bytes: bytes) -> tuple[bytes, bytes | None, bytes | None]:
    if len(zip_bytes) > MAX_UPLOAD_BYTES:
        raise TraktImportError("trakt.import.error.too_large")
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            accounts = _read_member(archive, ACCOUNTS_MEMBER)
            db = _read_member(archive, DB_MEMBER)
            state = _read_member(archive, JELLYFIN_MEMBER)
    except TraktImportError:
        raise
    except Exception:
        raise TraktImportError("trakt.import.error.zip") from None
    if accounts is None:
        raise TraktImportError("trakt.import.error.member")
    return accounts, db, state


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:  # includes JSONDecodeError and UnicodeDecodeError
        raise TraktImportError("trakt.import.error.json") from None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _timestamp(value: Any) -> datetime | None:
    seconds = _number(value)
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _read_db(raw: bytes) -> tuple[dict[str, tuple[bool, float]], list[tuple[str, str, bool]]]:
    """`account_settings` and `account_items`, read from a read-only temp copy."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / DB_MEMBER
        path.write_bytes(raw)
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
            conn.execute("PRAGMA trusted_schema = OFF")
            steps = 0

            def over_budget() -> int:
                nonlocal steps
                steps += 1
                return 1 if steps > QUERY_BUDGET_STEPS else 0  # non-zero aborts the query

            conn.set_progress_handler(over_budget, PROGRESS_INTERVAL)
            # As for a restore: plain tables only, so no view can stand in for one.
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('view', 'trigger')"
            ).fetchone():
                raise TraktImportError("trakt.import.error.sqlite")
            settings_rows = conn.execute(
                "SELECT username, enabled, last_synced FROM account_settings LIMIT ?",
                (MAX_ROWS + 1,),
            ).fetchall()
            item_rows = conn.execute(
                "SELECT username, item_key, enabled FROM account_items LIMIT ?",
                (MAX_ROWS + 1,),
            ).fetchall()
            if len(settings_rows) > MAX_ROWS or len(item_rows) > MAX_ROWS:
                raise TraktImportError("trakt.import.error.sqlite")
        except sqlite3.Error:
            raise TraktImportError("trakt.import.error.sqlite") from None
        finally:
            if conn is not None:
                conn.close()
    settings = {
        str(username): (bool(enabled), _number(last) or 0.0)
        for username, enabled, last in settings_rows
        if isinstance(username, str)
    }
    items = [
        (username, key.strip(), bool(enabled))
        for username, key, enabled in item_rows
        if isinstance(username, str) and isinstance(key, str) and key.strip()
    ]
    return settings, items


def _parse(zip_bytes: bytes) -> _OldBackup:
    accounts_raw, db_raw, state_raw = _members(zip_bytes)
    data = _json(accounts_raw)
    state = _json(state_raw) if state_raw is not None else None
    settings, items = _read_db(db_raw) if db_raw is not None else ({}, [])
    if not isinstance(data, dict) or not isinstance(data.get("accounts", []), list):
        raise TraktImportError("trakt.import.error.json")
    json_last = data.get("last_synced") or {}
    if not isinstance(json_last, dict):
        raise TraktImportError("trakt.import.error.json")

    warnings: list[Warning] = []
    accounts: dict[str, _OldAccount] = {}
    for entry in data.get("accounts") or []:
        if not isinstance(entry, dict):
            raise TraktImportError("trakt.import.error.json")
        username = str(entry.get("username") or "").strip()
        access = str(entry.get("access_token") or "").strip()
        refresh = str(entry.get("refresh_token") or "").strip()
        if not username or not access:
            warnings.append(("trakt.import.warning.skipped_account", {}))
            continue
        # The old app reads the sync point from its database once it has a row.
        if username in settings:
            enabled, last = settings[username]
        else:
            enabled, last = True, json_last.get(username)
        accounts[username] = _OldAccount(
            username=username,
            tokens=Tokens(access, refresh, _timestamp(entry.get("expires_at")) or EPOCH),
            enabled=enabled,
            last_synced=_timestamp(last),
        )

    selected: list[str] | None = None
    if state is not None:
        if not isinstance(state, dict):
            raise TraktImportError("trakt.import.error.json")
        users = state.get("selected_users") or []
        if state.get("initialized") and isinstance(users, list):
            selected = [str(u) for u in users if str(u)]

    rules: list[tuple[str, str, bool]] = []
    ignored: set[str] = set()
    for username, key, send in items:
        if username in accounts:
            rules.append((username, key, send))
        else:
            ignored.add(username)
    warnings.extend(
        ("trakt.import.warning.ignored_rules", {"name": name}) for name in sorted(ignored)
    )
    return _OldBackup(list(accounts.values()), rules, selected, warnings)


def _provider_tokens(key: str) -> frozenset[str]:
    provider, _, value = key.partition(":")
    provider, value = provider.strip().lower(), value.strip()
    if provider == "imdb":
        return ExternalIds(imdb=value).tokens("movie")
    if provider in ("tmdb", "tvdb") and value.isdigit():
        return ExternalIds(**{provider: int(value)}).tokens("movie")
    return frozenset()


async def _lookup(
    keys: list[str], jellyfin: JellyfinSource | None, warnings: list[Warning]
) -> dict[str, tuple[MediaKind | Literal["series"], ExternalIds, str]]:
    if not keys:
        return {}
    if jellyfin is None:
        warnings.append(("trakt.import.warning.no_jellyfin", {}))
        return {}
    try:
        found = await jellyfin.items_by_id(keys)
    except (httpx.HTTPError, ValueError, KeyError):  # incl. a bad body or an item without Id
        raise TraktImportError("trakt.import.error.jellyfin") from None
    return {item_id.lower(): value for item_id, value in found.items()}


def _map_rule(
    key: str, items: dict[str, tuple[MediaKind | Literal["series"], ExternalIds, str]]
) -> tuple[str, frozenset[str]] | None:
    """The rule's (kind, tokens), or None when it cannot be mapped."""
    if key.partition(":")[0].strip().lower() in PROVIDERS:
        tokens = _provider_tokens(key)
        return ("movie", tokens) if tokens else None
    item = items.get(key.lower())
    if item is None:
        return None
    kind, ids, _name = item
    namespace: Literal["movie", "show"] = "show" if kind == "series" else "movie"
    tokens = ids.tokens(namespace)
    return (namespace, tokens) if tokens else None


DateKey = tuple[str, str, int | None, int | None]  # (kind, token, season, episode)


def _jellyfin_dates(
    facts: list[WatchFact], account_sources: dict[str, str]
) -> dict[DateKey, list[datetime]]:
    """Watch dates of the source people's Jellyfin facts, by title token (and S/E)."""
    out: dict[DateKey, list[datetime]] = defaultdict(list)
    for f in facts:
        if account_sources.get(f.account_id) != JELLYFIN or f.watched_at is None:
            continue
        namespace: Literal["movie", "show"] = "movie" if f.kind == "movie" else "show"
        for token in f.ids.tokens(namespace):
            out[(f.kind, token, f.season, f.episode)].append(f.watched_at)
    return out


def _old_app_date(
    kind: str,
    tokens: frozenset[str],
    season: int | None,
    episode: int | None,
    dates: dict[DateKey, list[datetime]],
    last_synced: datetime,
) -> datetime | None:
    """The newest Jellyfin date of the title at or before the old sync point.

    The old app compared Jellyfin dates only, so a title is taken as already
    sent only when one of them is not after `last_synced`. Two approximations:
    the old app sent episodes by episode ids, while the match here is by show
    tokens plus season and episode numbers; and the rules are the ones in the
    backup, so a rule changed after `last_synced` is judged as it is now.
    """
    found = [
        d
        for token in tokens
        for d in dates.get((kind, token, season, episode), [])
        if d <= last_synced
    ]
    return max(found, default=None)


async def import_old_backup(
    zip_bytes: bytes,
    store: TraktStore,
    repo: Repo,
    people: PeopleService,
    jellyfin: JellyfinSource | None,
    now: datetime,
) -> ImportSummary:
    if repo.last_success_at() is None:
        # Without a refresh there are no facts, and nothing could be seeded.
        raise TraktImportError("trakt.import.error.no_refresh")
    # Unzipping, JSON and SQLite reads are blocking: keep them off the event loop.
    old = await asyncio.to_thread(_parse, zip_bytes)
    warnings = list(old.warnings)
    jellyfin_keys = sorted(
        {key.lower() for _, key, _ in old.rules if JELLYFIN_ITEM_RE.fullmatch(key.lower())}
    )
    items = await _lookup(jellyfin_keys, jellyfin, warnings)

    mapped: list[tuple[str, str, frozenset[str], bool]] = []
    unmapped: set[str] = set()
    for username, key, send in old.rules:
        rule = _map_rule(key, items)
        if rule is None:
            unmapped.add(key)
        else:
            mapped.append((username, rule[0], rule[1], send))

    # One transaction, run in a worker thread: planning every title is CPU-bound.
    # The thread holds the repo lock throughout, so nothing interleaves.
    seeded: dict[str, int] = {}

    def apply() -> list[str]:
        with repo.transaction():
            existing = {a.username: a for a in store.list_accounts()}
            account_ids: dict[str, int] = {}
            for acc in old.accounts:
                before = existing.get(acc.username)
                # An account already here keeps its enabled flag, and its tokens when
                # they outlive the backup's (they were refreshed since).
                tokens = acc.tokens
                if (
                    before is not None
                    and not before.needs_reconnect  # empty tokens never win
                    and before.tokens.expires_at > acc.tokens.expires_at
                ):
                    tokens = before.tokens
                account_id = store.add_account(acc.username, tokens, acc.last_synced or now)
                if before is None:
                    store.set_enabled(account_id, acc.enabled)
                if before is None or before.backlog_state == "none":
                    store.set_backlog_state(account_id, "pending")  # a finished backlog stays so
                if (
                    before is not None
                    and acc.last_synced is not None
                    and acc.last_synced < before.baseline_at
                    and not store.last_runs(account_id, 1)
                ):
                    store.set_baseline(account_id, acc.last_synced)
                account_ids[acc.username] = account_id
            for username, kind, rule_tokens, send in mapped:
                store.set_rule(account_ids[username], kind, rule_tokens, send)

            selected_people: list[str] = []
            if old.selected_users is None:
                store.set_source_people([])
            else:
                wanted = {JELLYFIN_PREFIX + uid for uid in old.selected_users}
                chosen = [p for p in people.list() if any(a.id in wanted for a in p.accounts)]
                if not chosen and wanted:
                    warnings.append(("trakt.import.warning.no_selected_user", {}))
                store.set_source_people([p.id for p in chosen])
                selected_people = [p.name for p in chosen]

            facts, plays, account_sources = source_data(repo, store, people)
            dates = _jellyfin_dates(facts, account_sources)
            has_jellyfin = any(account_sources.get(f.account_id) == JELLYFIN for f in facts)
            for acc in old.accounts:
                account_id = account_ids[acc.username]
                seeded[acc.username] = 0
                last_synced = acc.last_synced
                if last_synced is None:
                    continue
                if not has_jellyfin:
                    warnings.append(
                        ("trakt.import.warning.no_jellyfin_history", {"username": acc.username})
                    )
                account = store.get_account(account_id)
                if account is None:
                    raise RuntimeError("an imported Trakt account disappeared")
                # Baseline ignored: everything the planner would ever send counts.
                unbounded = replace(account, baseline_at=NO_BASELINE)
                rules = store.rules(account_id)
                sent = store.sent_for(account_id)

                def plan(mode: Literal["auto", "backlog"]) -> list[Candidate]:
                    return plan_account(
                        unbounded,
                        facts,
                        plays,
                        account_sources,
                        rules,
                        sent,
                        timedelta(0),  # only first sends and held rows are used here
                        now,
                        mode,
                    ).send

                def old_date(c: Candidate) -> datetime | None:
                    return _old_app_date(c.kind, c.tokens, c.season, c.episode, dates, last_synced)

                rows: list[SentEntry] = []
                for cand in plan("auto"):
                    when = old_date(cand) if cand.ledger_id is None else None
                    if when is not None:
                        rows.append(replace(ledger_entry(cand, ORIGIN, now), watched_at=when))
                # Titles held when the account was connected here before the import.
                held = sorted(
                    {c.ledger_id for c in plan("backlog") if c.ledger_id is not None and old_date(c)}
                )
                store.record_sent(account_id, rows)
                for sent_id in held:
                    store.relabel_origin(sent_id, ORIGIN)
                seeded[acc.username] = len(rows) + len(held)
        return selected_people

    selected_people = await asyncio.to_thread(apply)

    logger.info(
        "Imported %d Trakt accounts, %d rules (%d unmapped)",
        len(old.accounts),
        len(mapped),
        len(unmapped),
    )
    return ImportSummary(
        accounts=[a.username for a in old.accounts],
        rules_mapped=len(mapped),
        rules_unmapped=sorted(unmapped),
        source_people=selected_people,
        seeded=seeded,
        warnings=warnings,
    )
