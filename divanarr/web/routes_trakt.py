"""Trakt page: accounts, device-flow connect, sync actions, source people, recent watches."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from divanarr.db import _parse_utc
from divanarr.trakt.client import TraktError, Tokens
from divanarr.trakt.store import TraktAccount
from divanarr.trakt.sync import source_data
from divanarr.web.deps import is_htmx, render

router = APIRouter(prefix="/trakt")

RECENT_LIMIT = 20
DEFAULT_INTERVAL = 5
SLOW_DOWN_STEP = 5
_EPOCH = datetime.min.replace(tzinfo=UTC)


@dataclass
class _Recent:
    title: str
    year: int | None
    season: int | None
    episode: int | None
    person: str
    when: datetime | None
    poster: str | None
    sources: set[str]


def _require_trakt(request: Request) -> None:
    """Every write needs Trakt configured; without it the routes do not exist."""
    if request.app.state.trakt_store is None:
        raise HTTPException(status_code=404)


def _account_or_404(request: Request, account_id: int) -> TraktAccount:
    account = request.app.state.trakt_store.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404)
    return account


def _done(request: Request) -> Response:
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return RedirectResponse("/trakt", status_code=303)


def _account_view(request: Request, account: TraktAccount) -> dict[str, Any]:
    runs = request.app.state.trakt_store.last_runs(account.id, 1)
    last = runs[0] if runs else None
    skipped = 0
    if last is not None:
        try:
            skipped = len(json.loads(last["skipped"] or "[]"))
        except (TypeError, ValueError):
            skipped = 0
    return {
        "id": account.id,
        "username": account.username,
        "enabled": account.enabled,
        "backlog_pending": account.backlog_state == "pending",
        "last": last,
        "last_at": _parse_utc(last["started_at"]) if last else None,
        "skipped": skipped,
    }


def _recent_watches(request: Request) -> list[_Recent]:
    """The latest watches of the source people, one row per person and title."""
    state = request.app.state
    facts, plays, account_sources = source_data(state.repo, state.trakt_store, state.people)
    selected = set(state.trakt_store.source_people())
    owner = {
        a.id: person.name
        for person in state.people.list()
        if person.id in selected
        for a in person.accounts
    }
    rows: dict[tuple, _Recent] = {}

    def add(account_id, kind, title, show_title, year, season, episode, when, poster) -> None:
        name = owner.get(account_id)
        if name is None:
            return
        shown = (show_title or title) if kind == "episode" else title
        key = (name, kind, shown.casefold(), year if kind == "movie" else None, season, episode)
        row = rows.get(key)
        if row is None:
            row = rows[key] = _Recent(
                shown, year if kind == "movie" else None, season, episode, name, None, None, set()
            )
        row.sources.add(account_sources[account_id])
        if when is not None and (row.when is None or when > row.when):
            row.when = when
        row.poster = row.poster or poster

    for f in facts:
        add(f.account_id, f.kind, f.title, f.show_title, f.year, f.season, f.episode,
            f.watched_at, f.poster)
    for p in plays:
        if p.watched:
            add("tracearr:" + p.tracearr_user_id, p.kind, p.title, p.show_title, p.year,
                p.season, p.episode, p.stopped_at or p.started_at, None)
    ordered = sorted(rows.values(), key=lambda r: r.when or _EPOCH, reverse=True)
    return ordered[:RECENT_LIMIT]


@router.get("", response_model=None)
def trakt_page(request: Request) -> Response:
    state = request.app.state
    if state.trakt_store is None:
        return render(request, "trakt.html", configured=False)
    people = state.people.list()
    source = set(state.trakt_store.source_people())
    return render(
        request,
        "trakt.html",
        configured=True,
        accounts=[_account_view(request, a) for a in state.trakt_store.list_accounts()],
        people=people,
        monitored=source,
        monitored_count=len(source),
        sheet_action="/trakt/people",
        recent=_recent_watches(request),
    )


@router.post("/people")
def set_people(
    request: Request, person_id: Annotated[list[int] | None, Form()] = None
) -> Response:
    _require_trakt(request)
    request.app.state.trakt_store.set_source_people(person_id or [])
    return _done(request)


@router.post("/sync")
async def sync_all(request: Request) -> Response:
    _require_trakt(request)
    await request.app.state.trakt_syncer.run()
    return _done(request)


@router.post("/connect", response_model=None)
async def connect(request: Request) -> Response:
    _require_trakt(request)
    try:
        started = await request.app.state.trakt_client.start_device()
        flow = {
            "device_code": str(started["device_code"]),
            "user_code": str(started["user_code"]),
            "url": str(started["verification_url"]),
            "interval": max(int(started.get("interval", DEFAULT_INTERVAL)), 1),
        }
    except (TraktError, KeyError, TypeError, ValueError):
        return render(request, "partials/device_flow.html", state="failed")
    return render(request, "partials/device_flow.html", state="code", **flow)


def _device_end(request: Request, state: str) -> Response:
    """Replace the whole device card (not just the poll form) with a message and retry."""
    response = render(request, "partials/device_flow.html", state=state)
    response.headers["HX-Retarget"] = "#device-flow"
    response.headers["HX-Reswap"] = "outerHTML"
    return response


@router.post("/connect/poll", response_model=None)
async def connect_poll(
    request: Request,
    device_code: Annotated[str, Form()] = "",
    interval: Annotated[int, Form()] = DEFAULT_INTERVAL,
) -> Response:
    _require_trakt(request)
    state = request.app.state
    interval = min(max(interval, 1), 60)
    try:
        result = await state.trakt_client.poll_device(device_code)
        if isinstance(result, Tokens):
            await _save_account(request, result)
            return _done(request)
    except TraktError:
        return _device_end(request, "failed")
    if result in ("expired", "denied"):
        return _device_end(request, result)
    if result == "slow_down":
        interval += SLOW_DOWN_STEP
    return render(
        request, "partials/device_flow.html", state="poll",
        device_code=device_code, interval=interval,
    )


async def _save_account(request: Request, tokens: Tokens) -> None:
    state = request.app.state
    username = await state.trakt_client.username(tokens)
    store = state.trakt_store
    known = next((a for a in store.list_accounts() if a.username == username), None)
    account_id = store.add_account(username, tokens, baseline_at=datetime.now(UTC))
    # A reconnect must not reopen a backlog the user already settled.
    if known is None or known.backlog_state == "none":
        store.set_backlog_state(account_id, "pending")


@router.post("/{account_id}/enabled")
def set_enabled(
    request: Request, account_id: int, enabled: Annotated[str, Form()] = "0"
) -> Response:
    _require_trakt(request)
    _account_or_404(request, account_id)
    request.app.state.trakt_store.set_enabled(account_id, enabled == "1")
    return _done(request)


@router.post("/{account_id}/sync")
async def sync_one(request: Request, account_id: int) -> Response:
    _require_trakt(request)
    _account_or_404(request, account_id)
    await request.app.state.trakt_syncer.run(account_id)
    return _done(request)


@router.post("/{account_id}/delete")
def delete(request: Request, account_id: int) -> Response:
    _require_trakt(request)
    _account_or_404(request, account_id)
    request.app.state.trakt_store.delete_account(account_id)
    return _done(request)
