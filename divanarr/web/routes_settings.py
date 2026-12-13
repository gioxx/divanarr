"""Settings page: people, sources, links, diagnostics, maintenance, backup and restore."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.datastructures import UploadFile

from divanarr import db as db_module
from divanarr import i18n
from divanarr.catalog import build_catalog
from divanarr.db import SCHEMA_VERSION, Repo, connect, migrate
from divanarr.links import ICON_LABELS, ICONS, MAX_LINKS, LinkError, LinksService
from divanarr.people import MAX_NAME_LENGTH, PeopleService
from divanarr.run_errors import HIDE_URL_ERRORS_SQL
from divanarr.trakt.importer import ImportSummary, TraktImportError, import_old_backup
from divanarr.trakt.sync import source_data
from divanarr.trakt.titles import list_titles
from divanarr.web.deps import (
    HIDE_MISSING_KEY,
    hide_missing,
    is_htmx,
    lang,
    library_source_names,
    rebuild_catalog,
    render,
    templates,
)

logger = logging.getLogger("divanarr.web")
router = APIRouter()

DB_NAME = "divanarr.db"
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
CHUNK = 1024 * 1024
MULTIPART_OVERHEAD = 64 * 1024
RUN_ORDER = ("jellyfin", "plex", "tracearr", "tracearr-seasons", "tracearr-plays")
REQUIRED_TABLES = frozenset(
    {"accounts", "people", "person_accounts", "kv", "watch_facts", "seasons", "refresh_runs"}
)
# Not required of an old backup (migrate() adds them), but checked once it is upgraded.
UPGRADED_TABLES = frozenset({"links"})
NOTICES = frozenset({"renamed", "moved", "cleared", "restored"})
LINK_DIRECTIONS = ("up", "down")


class RestoreError(Exception):
    """An upload that cannot be restored; `key` is an i18n key under settings.error."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


templates.env.filters["human_size"] = human_size


def _trakt_row(state) -> dict | None:
    """What the Sources card shows about Trakt; None when it is not configured."""
    store = getattr(state, "trakt_store", None)
    if store is None:
        return None
    accounts = store.list_accounts()
    last = None
    for account in accounts:
        runs = store.last_runs(account.id, 1)
        if runs:
            when = db_module.parse_utc(runs[0]["started_at"])
            last = when if last is None or when > last else last
    events = getattr(state, "tracearr_events", None)
    return {
        "accounts": len(accounts),
        "last": last,
        "listener": None if events is None else bool(events.connected),
    }


def _trakt_accounts(state) -> list:
    """The accounts the Trakt defaults card lists; empty when Trakt is not configured."""
    store = getattr(state, "trakt_store", None)
    return [] if store is None else store.list_accounts()


def _links_context(
    request: Request,
    link_error: str | None = None,
    link_form: dict | None = None,
    link_notice: str | None = None,
) -> dict:
    """What partials/links_card.html needs; `link_form` is a refused submission to show again."""
    return {
        "links": request.app.state.links.list(),
        "link_icons": ICONS,
        "link_icon_labels": ICON_LABELS,
        "link_error": link_error,
        "link_form": link_form,
        "link_notice": link_notice,
        "max_links": MAX_LINKS,
    }


def _page(
    request: Request,
    *,
    status_code: int = 200,
    error: str | None = None,
    imported: ImportSummary | None = None,
    links_ctx: dict | None = None,
) -> HTMLResponse:
    state = request.app.state
    people = state.people.list()
    usernames = {a.id: a.username for a in state.repo.list_accounts()}
    runs = state.repo.last_runs()
    ordered = [n for n in RUN_ORDER if n in runs] + sorted(n for n in runs if n not in RUN_ORDER)
    notice = request.query_params.get("notice")
    return render(
        request,
        "settings.html",
        status_code=status_code,
        people=people,
        household=[p for p in people if p.household],
        friends=[p for p in people if not p.household],
        runs=[(name, runs[name]) for name in ordered],
        untitled=[
            (title, usernames.get(account_id, account_id))
            for title, account_id in state.catalog.titles_without_ids()
        ],
        poster_status=state.posters.status(),
        error=error,
        imported=imported,
        trakt=_trakt_row(state),
        trakt_accounts=_trakt_accounts(state),
        hide_missing=hide_missing(request),
        library={name: count for name, (_, count) in state.repo.library_sources().items()},
        library_names=library_source_names(request.app),
        notice=notice if notice in NOTICES else None,
        **(links_ctx or _links_context(request)),
    )


def _bad_request(request: Request, key: str) -> HTMLResponse:
    return _page(request, status_code=400, error=i18n.t(lang(request), key))


def _done(request: Request, notice: str) -> Response:
    if is_htmx(request):
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return RedirectResponse(f"/settings?notice={notice}", status_code=303)


@router.get("/settings", response_model=None)
def settings_page(request: Request) -> Response:
    return _page(request)


@router.post("/settings/people/{person_id}/rename", response_model=None)
def rename_person(
    request: Request, person_id: int, name: Annotated[str, Form()] = ""
) -> Response:
    state = request.app.state
    if person_id not in {pid for pid, _ in state.repo.list_people()}:
        return Response("unknown person", status_code=404)
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_NAME_LENGTH:
        return _bad_request(request, "settings.error.name")
    state.people.rename(person_id, cleaned)
    rebuild_catalog(request.app)
    return _done(request, "renamed")


@router.post("/settings/accounts/{account_id}/move", response_model=None)
def move_account(
    request: Request, account_id: str, person_id: Annotated[str, Form()] = ""
) -> Response:
    state = request.app.state
    if account_id not in {a.id for a in state.repo.list_accounts()}:
        return Response("unknown account", status_code=404)
    target: int | None
    if person_id == "new":
        target = None
    else:
        try:
            target = int(person_id)
        except ValueError:
            return _bad_request(request, "settings.error.person")
        if target not in {pid for pid, _ in state.repo.list_people()}:
            return Response("unknown person", status_code=404)
    state.people.move_account(account_id, target)
    rebuild_catalog(request.app)
    return _done(request, "moved")


@router.post("/settings/library", response_model=None)
def set_library(request: Request, hide_missing: Annotated[str, Form()] = "") -> Response:
    request.app.state.repo.kv_set(HIDE_MISSING_KEY, hide_missing == "1")
    return RedirectResponse("/settings", status_code=303)


TRAKT_DEFAULT_KINDS = ("movie", "show")
TRAKT_DEFAULT_SEND = {"1": True, "0": False}


@router.post("/settings/trakt-defaults", response_model=None)
def set_trakt_default(
    request: Request,
    account_id: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    send: Annotated[str, Form()] = "",
) -> Response:
    """Set one account's default for movies or shows; titles known today keep their outcome."""
    state = request.app.state
    store = state.trakt_store
    if store is None:
        return Response("Trakt is not configured", status_code=404)
    if (
        kind not in TRAKT_DEFAULT_KINDS
        or send not in TRAKT_DEFAULT_SEND
        or not (account_id.isascii() and account_id.isdecimal())
        or len(account_id) > 19  # longer than SQLite's largest integer
    ):
        return Response("invalid default", status_code=400)
    # Every known title, not only those in the library, so each keeps its outcome.
    known = list_titles(*source_data(state.repo, store, state.people))
    try:
        store.set_default(int(account_id), kind, TRAKT_DEFAULT_SEND[send], known)
    except (LookupError, OverflowError):  # an id SQLite cannot bind belongs to no account
        return Response("unknown account", status_code=404)
    if is_htmx(request):
        return render(
            request, "partials/trakt_defaults.html", trakt_accounts=store.list_accounts()
        )
    return RedirectResponse("/settings", status_code=303)


def _link_id(raw: str) -> int | None:
    """A path id as an int, or None when it cannot name a link (non-ASCII, signed, too long)."""
    if not (raw.isascii() and raw.isdecimal()) or len(raw) > 19:  # SQLite's largest integer
        return None
    return int(raw)


# HTMX answers render the card plus out-of-band copies of the sidebar group and header menu.
LINKS_CARD = "partials/links_card_response.html"


def _links_done(request: Request) -> Response:
    if is_htmx(request):
        return render(request, LINKS_CARD, **_links_context(request))
    return RedirectResponse("/settings", status_code=303)


def _link_missing(request: Request) -> Response:
    """A link that is gone (deleted in another tab): HTMX gets the current card and a notice."""
    if is_htmx(request):
        notice = i18n.t(lang(request), "settings.links.gone")
        return render(request, LINKS_CARD, **_links_context(request, link_notice=notice))
    return Response("unknown link", status_code=404)


def _links_refused(request: Request, exc: LinkError, form: dict) -> HTMLResponse:
    message = i18n.t(lang(request), exc.key, max=MAX_LINKS)
    ctx = _links_context(request, message, form)
    if is_htmx(request):
        return render(request, LINKS_CARD, status_code=400, **ctx)
    return _page(request, status_code=400, links_ctx=ctx)


@router.post("/settings/links", response_model=None)
def add_link(
    request: Request,
    name: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    icon: Annotated[str, Form()] = "",
) -> Response:
    try:
        request.app.state.links.add(name, url, icon)
    except LinkError as exc:
        return _links_refused(request, exc, {"id": None, "name": name, "url": url, "icon": icon})
    return _links_done(request)


@router.post("/settings/links/{link_id}", response_model=None)
def update_link(
    request: Request,
    link_id: str,
    name: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    icon: Annotated[str, Form()] = "",
) -> Response:
    target = _link_id(link_id)
    if target is None:
        return _link_missing(request)
    try:
        request.app.state.links.update(target, name, url, icon)
    except (LookupError, OverflowError):
        return _link_missing(request)
    except LinkError as exc:
        return _links_refused(request, exc, {"id": target, "name": name, "url": url, "icon": icon})
    return _links_done(request)


@router.post("/settings/links/{link_id}/move", response_model=None)
def move_link(
    request: Request, link_id: str, direction: Annotated[str, Form()] = ""
) -> Response:
    target = _link_id(link_id)
    if target is None:
        return _link_missing(request)
    if direction not in LINK_DIRECTIONS:
        return Response("invalid direction", status_code=400)
    try:
        request.app.state.links.move(target, direction)
    except (LookupError, OverflowError):
        return _link_missing(request)
    return _links_done(request)


@router.post("/settings/links/{link_id}/delete", response_model=None)
def delete_link(request: Request, link_id: str) -> Response:
    target = _link_id(link_id)
    if target is None:
        return _link_missing(request)
    try:
        request.app.state.links.delete(target)
    except (LookupError, OverflowError):
        return _link_missing(request)
    return _links_done(request)


@router.post("/settings/posters/clear")
def clear_posters(request: Request) -> Response:
    request.app.state.posters.clear()
    return _done(request, "cleared")


def _strip_trakt_tokens(conn: sqlite3.Connection) -> None:
    """Blank every Trakt token: backups never hold them, restored accounts reconnect."""
    conn.execute("PRAGMA secure_delete = ON")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "trakt_accounts" in tables:
        with conn:
            conn.execute("UPDATE trakt_accounts SET access_token = '', refresh_token = ''")


def _backup_bytes(conn: sqlite3.Connection, lock: threading.RLock) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / DB_NAME
        dest = sqlite3.connect(target)
        try:
            with lock:
                conn.backup(dest)
            dest.execute("PRAGMA journal_mode = DELETE")
            _strip_trakt_tokens(dest)
            # VACUUM rewrites the file, so no freed page keeps a copy of a token.
            dest.execute("VACUUM")
        finally:
            dest.close()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(target, DB_NAME)
    return buffer.getvalue()


@router.get("/settings/backup")
def backup(request: Request) -> Response:
    state = request.app.state
    payload = _backup_bytes(state.conn, state.repo.lock)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    return Response(
        payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="divanarr-backup-{stamp}.zip"'},
    )


def _extract_database(upload: Path, target: Path) -> None:
    """Copy the single `divanarr.db` member to `target`; never extracts by archive path."""
    try:
        with zipfile.ZipFile(upload) as archive:
            try:
                member = archive.getinfo(DB_NAME)
            except KeyError:
                raise RestoreError("settings.error.member") from None
            written = 0
            with archive.open(member) as source, target.open("wb") as out:
                while chunk := source.read(CHUNK):
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES:
                        raise RestoreError("settings.error.too_large")
                    out.write(chunk)
    except RestoreError:
        raise
    except Exception:
        raise RestoreError("settings.error.zip") from None


def _reference_columns() -> dict[str, set[str]]:
    """Column names per required table in a freshly migrated database."""
    ref = sqlite3.connect(":memory:")
    try:
        db_module.migrate(ref)
        return {
            table: {r[1] for r in ref.execute(f"PRAGMA table_info({table})")}
            for table in REQUIRED_TABLES | UPGRADED_TABLES
        }
    finally:
        ref.close()


def _structural_checks(conn: sqlite3.Connection) -> int:
    """Schema version, no triggers or views, all required tables; returns the version."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 1 <= version <= SCHEMA_VERSION:
        raise RestoreError("settings.error.version")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone():
        raise RestoreError("settings.error.version")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not REQUIRED_TABLES <= tables:
        raise RestoreError("settings.error.version")
    return version


def _open_readonly(path: Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        raise RestoreError("settings.error.sqlite") from None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA trusted_schema = OFF")
    return conn


def _upgrade_database(path: Path) -> None:
    """Bring an older staged backup up to the current schema, on a copy swapped in place.

    The staged file is only read read-only until it has passed the cheap structural
    checks; the app's own `migrate()` then runs on a copy in the same directory.
    """
    probe = _open_readonly(path)
    try:
        if _structural_checks(probe) == SCHEMA_VERSION:
            return
    except sqlite3.Error:
        raise RestoreError("settings.error.sqlite") from None
    finally:
        probe.close()
    copy: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=".restore-migrate-", suffix=".tmp", dir=path.parent)
        os.close(fd)
        copy = Path(name)
        shutil.copyfile(path, copy)
        conn = sqlite3.connect(copy)
        try:
            conn.execute("PRAGMA trusted_schema = OFF")
            db_module.migrate(conn)
            conn.execute("PRAGMA journal_mode = DELETE")
        finally:
            conn.close()
        _remove_sidecars(copy)
        os.replace(copy, path)
    except sqlite3.Error:
        raise RestoreError("settings.error.sqlite") from None
    except OSError:
        logger.exception("could not prepare the staged backup")
        raise RestoreError("settings.error.io") from None
    finally:
        if copy is not None:
            copy.unlink(missing_ok=True)
            _remove_sidecars(copy)


def _validate_database(path: Path) -> None:
    conn = _open_readonly(path)
    try:
        _structural_checks(conn)
        for table, columns in _reference_columns().items():
            found = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if found != columns:
                raise RestoreError("settings.error.version")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RestoreError("settings.error.sqlite")
        try:
            repo = Repo(conn)
            people = PeopleService(repo)
            people.monitored()
            build_catalog(repo, people)
            repo.library_items()
            # Restored links are rendered as hrefs: hold them to the rules add() applies.
            LinksService(repo).check_stored()
        except Exception:
            raise RestoreError("settings.error.sqlite") from None
    except sqlite3.Error:
        raise RestoreError("settings.error.sqlite") from None
    finally:
        conn.close()


def _forget_tokens(path: Path) -> None:
    """An older backup may still carry tokens: they are never reused after a restore.

    Source errors holding a URL are withheld too, as the migration does for older files.
    """
    try:
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA trusted_schema = OFF")
            _strip_trakt_tokens(conn)
            with conn:
                conn.execute(HIDE_URL_ERRORS_SQL)  # a crafted current-schema backup
            conn.execute("PRAGMA journal_mode = DELETE")
        finally:
            conn.close()
    except sqlite3.Error:
        raise RestoreError("settings.error.sqlite") from None


def _prepare_restore(upload: Path, target: Path) -> None:
    _extract_database(upload, target)
    _upgrade_database(target)
    _validate_database(target)
    _forget_tokens(target)


async def _receive(file: UploadFile, target: Path) -> None:
    total = 0
    with target.open("wb") as out:
        while chunk := await file.read(CHUNK):
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise RestoreError("settings.error.too_large")
            out.write(chunk)


def _fsync_path(path: Path, flags: int = os.O_RDONLY) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def _open_state(db_path: Path, lock: threading.RLock, library_sources: list[str]):
    conn = connect(db_path)
    try:
        migrate(conn)
        repo = Repo(conn, lock)
        people = PeopleService(repo)
        return conn, repo, people, build_catalog(repo, people, library_sources=library_sources)
    except Exception:
        conn.close()
        raise


def _assign_state(app, opened) -> None:
    conn, repo, people, catalog = opened
    state = app.state
    state.conn, state.repo, state.people, state.catalog = conn, repo, people, catalog
    state.refresher.rebind(repo, people)
    state.links.rebind(repo)
    syncer = getattr(state, "trakt_syncer", None)
    if syncer is not None:
        syncer.rebind(repo, people)


def _make_prev(db_path: Path, prev: Path) -> None:
    """Keep a complete copy of the live file as `prev`: hard link, else atomic copy."""
    prev.unlink(missing_ok=True)
    try:
        os.link(db_path, prev)
        return
    except OSError:
        pass
    tmp = prev.with_name(prev.name + ".copying")
    try:
        shutil.copy2(db_path, tmp)
        _fsync_path(tmp)
        os.replace(tmp, prev)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _keep_leftover_prev(prev: Path) -> None:
    """A `.prev` left by an earlier failed rollback may be the only copy of old data."""
    if not prev.exists():
        return
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    kept = prev.with_name(f"{prev.name}-{stamp}")
    os.replace(prev, kept)
    logger.warning("found a leftover %s from an earlier restore; kept it as %s", prev, kept)


def _swap_database(app, db_path: Path, staged: Path) -> None:
    """Replace the live database file and reconnect, rolling back on failure.

    The refresher lock must be held. The repo lock is held for the whole swap, so no
    threadpool request uses the connection while it is closed and replaced. The old
    file is kept as `.prev` until the new one is open, migrated and has produced a
    catalog. `.prev` is only removed once it is no longer the sole copy of the
    original data.
    """
    lock = app.state.repo.lock
    with lock:
        _swap_database_locked(app, db_path, staged, lock)


def _swap_database_locked(app, db_path: Path, staged: Path, lock: threading.RLock) -> None:
    prev = db_path.with_name(db_path.name + ".prev")
    try:
        _keep_leftover_prev(prev)
    except OSError as exc:
        logger.exception("could not set aside a leftover %s", prev)
        raise RestoreError("settings.error.swap") from exc  # nothing touched yet
    app.state.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    app.state.conn.close()
    replaced = False
    try:
        _remove_sidecars(db_path)
        _make_prev(db_path, prev)
        _fsync_path(staged)
        os.replace(staged, db_path)
        replaced = True
        _fsync_path(db_path.parent)
        opened = _open_state(db_path, lock, library_source_names(app))
    except Exception as exc:
        logger.exception("restore failed, rolling back")
        try:
            if replaced:
                os.replace(prev, db_path)
            else:
                prev.unlink(missing_ok=True)  # live file untouched; prev is only a copy
            _remove_sidecars(db_path)
            _assign_state(app, _open_state(db_path, lock, library_source_names(app)))
        except Exception:
            logger.critical(
                "rollback after failed restore failed (original error: %r); "
                "previous data may be in %s", exc, prev, exc_info=True,
            )
            raise RestoreError("settings.error.swap_failed") from exc
        raise RestoreError("settings.error.swap") from exc
    _assign_state(app, opened)
    prev.unlink(missing_ok=True)


def _trakt_paused(state) -> contextlib.AbstractAsyncContextManager[None]:
    """Block Trakt syncs during the swap; a no-op when Trakt is not configured."""
    syncer = getattr(state, "trakt_syncer", None)
    return syncer.paused() if syncer is not None else contextlib.nullcontext()


def _reset_trakt_accounts(state) -> None:
    """After a restore, no Trakt account may resend what the restored ledger lacks."""
    store = getattr(state, "trakt_store", None)
    if store is not None:
        store.reset_all_accounts(datetime.now(UTC))


def _length_refused(request: Request) -> Response | None:
    """The Content-Length rules every upload shares: required, and within the cap."""
    length = request.headers.get("content-length", "")
    if not (length.isascii() and length.isdigit()):
        return Response("Content-Length required", status_code=411)
    if int(length) > MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD:
        return _bad_request(request, "settings.error.too_large")
    return None


async def _read_all(file: UploadFile) -> bytes:
    out = bytearray()
    while chunk := await file.read(CHUNK):
        out.extend(chunk)
        if len(out) > MAX_UPLOAD_BYTES:
            raise RestoreError("settings.error.too_large")
    return bytes(out)


@router.post("/settings/import/trakt", response_model=None)
async def import_trakt(request: Request) -> Response:
    state = request.app.state
    if getattr(state, "trakt_store", None) is None:
        return Response("Trakt is not configured", status_code=404)
    if (refused := _length_refused(request)) is not None:
        return refused
    form = await request.form()
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            return _bad_request(request, "trakt.import.error.zip")
        try:
            payload = await _read_all(file)
        except RestoreError as exc:
            return _bad_request(request, exc.key)
        jellyfin = next((s for s in getattr(state, "sources", []) if s.name == "jellyfin"), None)
        try:
            # Same order as a restore: no refresh or sync may interleave with the import.
            async with state.refresher.paused(), state.trakt_syncer.paused():
                summary = await import_old_backup(
                    payload, state.trakt_store, state.repo, state.people, jellyfin,
                    datetime.now(UTC),
                )
        except TraktImportError as exc:
            return _bad_request(request, str(exc))
    finally:
        await form.close()
    return _page(request, imported=summary)


@router.post("/settings/restore", response_model=None)
async def restore(request: Request) -> Response:
    state = request.app.state
    data_dir: Path = state.settings.data_dir
    if (refused := _length_refused(request)) is not None:
        return refused
    form = await request.form()
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            return _bad_request(request, "settings.error.zip")
        fd, upload_name = tempfile.mkstemp(prefix=".restore-upload-", suffix=".tmp", dir=data_dir)
        os.close(fd)
        fd, db_name = tempfile.mkstemp(prefix=".restore-db-", suffix=".tmp", dir=data_dir)
        os.close(fd)
        upload, staged = Path(upload_name), Path(db_name)
        try:
            await _receive(file, upload)
            await asyncio.to_thread(_prepare_restore, upload, staged)
            # This may wait for a Trakt sync in flight, which can sleep up to the
            # Retry-After cap (120 s) on a 429 before its single retry.
            async with state.refresher.paused(), _trakt_paused(state):
                _swap_database(request.app, data_dir / DB_NAME, staged)
                _reset_trakt_accounts(state)
        except RestoreError as exc:
            if exc.key == "settings.error.swap_failed":
                # The database connection is unusable, so no template can be rendered.
                return PlainTextResponse(i18n.t(lang(request), exc.key), status_code=400)
            return _bad_request(request, exc.key)
        finally:
            upload.unlink(missing_ok=True)
            staged.unlink(missing_ok=True)
    finally:
        await form.close()
    return _done(request, "restored")
