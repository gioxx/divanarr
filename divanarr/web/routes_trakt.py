"""Trakt page: accounts, device-flow connect, sync actions, source people, recent watches."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from divanarr.db import parse_utc, utc_iso
from divanarr.trakt.client import TraktError, Tokens
from divanarr.trakt.planner import TRACEARR_PREFIX, display_name
from divanarr.trakt.store import TraktAccount
from divanarr.trakt.sync import backlog_key, decode_skipped, source_data
from divanarr.trakt.titles import (
    RuleTitle,
    filter_in_library,
    filter_titles,
    list_titles,
    receives,
    rule_state,
    sort_key,
    tokens_of,
)
from divanarr.web.deps import hide_missing, is_htmx, render

router = APIRouter(prefix="/trakt")
logger = logging.getLogger("divanarr.web.trakt")

RECENT_LIMIT = 20
DEFAULT_INTERVAL = 5
DEFAULT_EXPIRES = 600
SLOW_DOWN_STEP = 5
_EPOCH = datetime.min.replace(tzinfo=UTC)
PAGE_SIZE = 50
TYPES = ("all", "movie", "show")
MODES = ("all", "unassigned", "new")
LETTERS = [*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "#"]
TITLES_URL = "/trakt/titles"
KEY_SEP = "\x1f"
RUN_LIMIT = 10
BACKLOG_MAX_AGE = timedelta(hours=1)
# The rule control's state -> the stored rule; None deletes it.
RULE_VALUE: dict[str, bool | None] = {"send": True, "block": False, "default": None}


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


def _int(value: str) -> int | None:
    """An ASCII-decimal string as an int; anything else (other scripts, signs) is None."""
    return int(value) if value.isascii() and value.isdecimal() else None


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
    skipped, by_reason = 0, {}
    if last is not None:
        skipped, by_reason, _ = decode_skipped(last["skipped"])
    return {
        "id": account.id,
        "username": account.username,
        "enabled": account.enabled,
        "backlog_pending": account.backlog_state == "pending",
        "last": last,
        "last_at": parse_utc(last["started_at"]) if last else None,
        "skipped": skipped,
        "skipped_reasons": sorted(by_reason.items(), key=lambda kv: (-kv[1], kv[0])),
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
            add(TRACEARR_PREFIX + p.tracearr_user_id, p.kind, p.title, p.show_title, p.year,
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
            "deadline": int(time.time()) + max(int(started.get("expires_in", DEFAULT_EXPIRES)), 1),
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
    deadline: Annotated[int, Form()] = 0,
) -> Response:
    _require_trakt(request)
    state = request.app.state
    interval = min(max(interval, 1), 60)
    # The code dies at its deadline; past it there is nothing left to ask Trakt.
    if deadline and time.time() > deadline:
        return _device_end(request, "expired")
    try:
        result = await state.trakt_client.poll_device(device_code)
        if isinstance(result, Tokens):
            await _save_account(request, result)
            return _done(request)
    except Exception as exc:
        # Only the type is logged: a message could carry the device code or a token.
        logger.warning("Trakt device poll failed: %s", type(exc).__name__)
        return _device_end(request, "failed")
    if result in ("expired", "denied"):
        return _device_end(request, result)
    if result == "slow_down":
        interval += SLOW_DOWN_STEP
    return render(
        request, "partials/device_flow.html", state="poll",
        device_code=device_code, interval=interval, deadline=deadline,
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


def _titles(request: Request) -> list[RuleTitle]:
    state = request.app.state
    facts, plays, account_sources = source_data(state.repo, state.trakt_store, state.people)
    return list_titles(facts, plays, account_sources)


def _row_view(
    title: RuleTitle, accounts: list[TraktAccount], rules: dict[int, dict[tuple[str, str], bool]]
) -> dict[str, Any]:
    chips = []
    for a in accounts:
        state = rule_state(title.kind, title.tokens, rules[a.id])
        chips.append(
            {
                "account_id": a.id,
                "username": a.username,
                "state": state,
                "sends": receives(title.kind, title.tokens, rules[a.id], a.defaults),
            }
        )
    return {
        "title_id": title.title_id,
        "dom_id": re.sub(r"\W", "-", f"{title.kind}-{title.title_id}"),
        "kind": title.kind,
        "title": title.title,
        "year": title.year,
        "poster": title.poster,
        "chips": chips,
    }


def _all_rules(request: Request, accounts: list[TraktAccount]) -> dict[int, dict]:
    return {a.id: request.app.state.trakt_store.rules(a.id) for a in accounts}


@router.get("/titles", response_model=None)
def titles_page(
    request: Request,
    kind: Annotated[str, Query(alias="type")] = "all",
    mode: Annotated[str, Query(alias="filter")] = "all",
    account: str = "",
    letter: str = "",
    q: str = "",
    after: str = "",
) -> Response:
    _require_trakt(request)
    store = request.app.state.trakt_store
    accounts = store.list_accounts()
    kind = kind if kind in TYPES else "all"
    mode = mode if mode in MODES else "all"
    account_id = _int(account)
    if account_id not in {a.id for a in accounts}:
        account_id = None
    letter = letter if letter in LETTERS else ""
    q = q.strip()
    after_key = tuple(after.split(KEY_SEP, 2)) if after else None
    if after_key is not None and len(after_key) != 3:
        after_key = None
    rules = _all_rules(request, accounts)
    listed = _titles(request)
    library = request.app.state.catalog.library
    if library is not None and hide_missing(request):
        listed = filter_in_library(listed, library)
    found = filter_titles(
        listed, kind=kind, mode=mode, account_id=account_id, letter=letter, q=q,
        rules=rules, defaults={a.id: a.defaults for a in accounts},
        enabled={a.id for a in accounts if a.enabled}, now=datetime.now(UTC),
    )
    # Keyset paging: continue strictly after the last row seen, whatever changed since.
    rest = [t for t in found if after_key is None or sort_key(t) > after_key]
    shown = rest[:PAGE_SIZE]
    params = {
        "type": kind if kind != "all" else "",
        "filter": mode if mode != "all" else "",
        "account": account_id or "",
        "letter": letter,
        "q": q,
    }
    params = {k: v for k, v in params.items() if v != ""}
    query = urlencode(params)
    more = None
    if len(rest) > PAGE_SIZE:
        more = f"{TITLES_URL}?" + urlencode({**params, "after": KEY_SEP.join(sort_key(shown[-1]))})
    ctx = {
        "rows": [_row_view(t, accounts, rules) for t in shown],
        "more_url": more,
        "next_url": TITLES_URL + (f"?{query}" if query else ""),
    }
    partial = is_htmx(request) and request.headers.get("hx-history-restore-request") != "true"
    if partial:
        response: HTMLResponse = render(request, "partials/rule_rows.html", **ctx)
    else:
        response = render(
            request, "trakt_titles.html", total=len(found), accounts=accounts, kind=kind,
            mode=mode, account_id=account_id, letter=letter, q=q,
            account_options=[(a.id, a.username) for a in accounts],
            letter_options=[(c, c) for c in LETTERS],
            active=sum(1 for v in (kind != "all", mode != "all", account_id, letter) if v),
            **ctx,
        )
    response.headers["Vary"] = "HX-Request"
    return response


@router.post("/rules", response_model=None)
def set_rule(
    request: Request,
    account_id: Annotated[int, Form()] = 0,
    kind: Annotated[str, Form()] = "",
    title_id: Annotated[str, Form()] = "",
    next_url: Annotated[str, Form(alias="next")] = "",
    state: Annotated[str, Form()] = "",
) -> Response:
    """Set one account's rule on one title; every token of the title gets the rule."""
    _require_trakt(request)
    if state not in RULE_VALUE:
        raise HTTPException(status_code=400)
    account = _account_or_404(request, account_id)
    titles = _titles(request)
    tokens = tokens_of(titles, kind, title_id)
    if tokens is None:
        raise HTTPException(status_code=404)
    store = request.app.state.trakt_store
    store.set_rule(account.id, kind, tokens, RULE_VALUE[state])
    if not is_htmx(request):
        back = next_url if next_url == TITLES_URL or next_url.startswith(TITLES_URL + "?") else TITLES_URL
        return RedirectResponse(back, status_code=303)
    accounts = store.list_accounts()
    title = next(t for t in titles if t.kind == kind and t.title_id == title_id)
    return render(
        request, "partials/rule_row.html",
        r=_row_view(title, accounts, _all_rules(request, accounts)), next_url=next_url,
    )


def _backlog_key(account_id: int) -> str:
    return f"trakt.backlog.{account_id}"


def _stored_preview(request: Request, account_id: int) -> tuple[dict[str, Any] | None, bool]:
    """The stored backlog preview and whether it is older than an hour."""
    stored = request.app.state.repo.kv_get(_backlog_key(account_id), None)
    if not isinstance(stored, dict) or not isinstance(stored.get("items"), list):
        return None, False
    at = parse_utc(stored.get("at")) if isinstance(stored.get("at"), str) else None
    return stored, at is None or datetime.now(UTC) - at > BACKLOG_MAX_AGE


def _backlog_view(
    request: Request, account: TraktAccount, message: tuple[str, dict[str, Any]] | None
) -> dict[str, Any]:
    stored, stale = _stored_preview(request, account.id)
    preview = None
    if stored is not None and not stale:
        preview = {
            "at": parse_utc(stored["at"]),
            "stamp": stored["at"],
            "items": [
                {"index": n, "title": i["title"], "kind": i["kind"],
                 "when": parse_utc(i["watched_at"])}
                for n, i in enumerate(stored["items"])
            ],
        }
    return {
        "preview": preview,
        "stale": stale,
        "message_key": message[0] if message else None,
        "message_args": message[1] if message else {},
    }


def _run_view(run: dict[str, Any]) -> dict[str, Any]:
    total, _, pairs = decode_skipped(run["skipped"])
    groups: dict[str, list[str]] = {}
    for name, reason in pairs:
        groups.setdefault(str(reason), []).append(str(name))
    return {**run, "when": parse_utc(run["started_at"]), "groups": groups,
            "skipped_total": total, "skipped_more": max(0, total - len(pairs))}


def _account_page(
    request: Request, account: TraktAccount, message: tuple[str, dict[str, Any]] | None = None
) -> Response:
    store = request.app.state.trakt_store
    rules = store.rules(account.id)
    receiving = sum(
        1 for t in _titles(request) if receives(t.kind, t.tokens, rules, account.defaults)
    )
    return render(
        request, "trakt_account.html",
        a=_account_view(request, account),
        runs=[_run_view(r) for r in store.last_runs(account.id, RUN_LIMIT)],
        receiving=receiving,
        titles_url=f"{TITLES_URL}?account={account.id}",
        **_backlog_view(request, account, message) if account.backlog_state == "pending" else {},
    )


async def _backlog_reply(
    request: Request, account: TraktAccount, message: tuple[str, dict[str, Any]] | None = None
) -> Response:
    """The backlog section again for htmx, the whole page for a plain form.

    Built in a worker thread: the whole page reads and plans every source title.
    """
    return await asyncio.to_thread(_backlog_reply_sync, request, account, message)


def _backlog_reply_sync(
    request: Request, account: TraktAccount, message: tuple[str, dict[str, Any]] | None = None
) -> Response:
    if is_htmx(request):
        return render(
            request, "partials/backlog.html",
            a=_account_view(request, account), **_backlog_view(request, account, message),
        )
    return _account_page(request, account, message)


def _not_pending(request: Request, account: TraktAccount) -> Response | None:
    """The backlog actions only exist while the backlog is pending."""
    if account.backlog_state == "pending":
        return None
    if is_htmx(request):
        # The page shows the real state of the backlog; a refresh tells the user.
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return RedirectResponse(f"/trakt/{account.id}", status_code=303)


def _backlog_done(request: Request, account_id: int) -> Response:
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return RedirectResponse(f"/trakt/{account_id}", status_code=303)


def _item(cand: Any) -> dict[str, Any]:
    return {
        "key": sorted(backlog_key(cand)),
        "title": display_name(cand.kind, cand.title, cand.show_title, cand.season, cand.episode),
        "kind": cand.kind,
        "watched_at": utc_iso(cand.watched_at),
    }


@router.get("/{account_id}", response_model=None)
def account_page(request: Request, account_id: int) -> Response:
    _require_trakt(request)
    return _account_page(request, _account_or_404(request, account_id))


@router.post("/{account_id}/backlog/preview", response_model=None)
async def backlog_preview(request: Request, account_id: int) -> Response:
    _require_trakt(request)
    account = _account_or_404(request, account_id)
    if (refused := _not_pending(request, account)) is not None:
        return refused
    try:
        candidates = await request.app.state.trakt_syncer.preview_backlog(account_id)
    except TraktError as exc:
        return await _backlog_reply(request, account, (f"trakt.backlog.error.{exc.kind}", {}))
    request.app.state.repo.kv_set(
        _backlog_key(account_id),
        {"at": utc_iso(datetime.now(UTC)), "items": [_item(c) for c in candidates]},
    )
    if is_htmx(request):
        return await _backlog_reply(request, account)
    return RedirectResponse(f"/trakt/{account_id}", status_code=303)


async def _finish_backlog(
    request: Request, account: TraktAccount, previewed: set, exclude: set
) -> Response:
    result = await request.app.state.trakt_syncer.send_backlog(account.id, previewed, exclude)
    request.app.state.repo.kv_delete(_backlog_key(account.id))
    if result.ok:
        return _backlog_done(request, account.id)
    return await _backlog_reply(
        request, account, ("trakt.backlog.send_failed", {"error": result.error or ""})
    )


@router.post("/{account_id}/backlog/send", response_model=None)
async def backlog_send(
    request: Request,
    account_id: int,
    keep: Annotated[list[str] | None, Form()] = None,
    at: Annotated[str, Form()] = "",
) -> Response:
    """Send the checked titles of the stored preview; the unchecked ones are excluded."""
    _require_trakt(request)
    account = _account_or_404(request, account_id)
    if (refused := _not_pending(request, account)) is not None:
        return refused
    stored, stale = _stored_preview(request, account_id)
    if stored is None:
        return await _backlog_reply(request, account, ("trakt.backlog.missing", {}))
    if stale:
        return await _backlog_reply(request, account, ("trakt.backlog.stale", {}))
    if at != stored["at"]:  # the form was built from another preview: its indices mean other titles
        return await _backlog_reply(request, account, ("trakt.backlog.changed", {}))
    items = stored["items"]
    indices = (_int(k) for k in keep or [])
    kept = {i for i in indices if i is not None and i < len(items)}
    if not kept:
        return await _backlog_reply(request, account, ("trakt.backlog.none_selected", {}))
    previewed = {frozenset(i["key"]) for i in items}
    exclude = {frozenset(i["key"]) for n, i in enumerate(items) if n not in kept}
    return await _finish_backlog(request, account, previewed, exclude)


@router.post("/{account_id}/backlog/dismiss", response_model=None)
async def backlog_dismiss(
    request: Request, account_id: int, at: Annotated[str, Form()] = ""
) -> Response:
    """Mark the backlog as seen and send none of it."""
    _require_trakt(request)
    account = _account_or_404(request, account_id)
    if (refused := _not_pending(request, account)) is not None:
        return refused
    stored, stale = _stored_preview(request, account_id)
    if stored is not None and not stale and at != stored["at"]:
        return await _backlog_reply(request, account, ("trakt.backlog.dismiss_changed", {}))
    if stored is None or stale:
        try:
            items = [_item(c) for c in await request.app.state.trakt_syncer.preview_backlog(account_id)]
        except TraktError as exc:
            return await _backlog_reply(request, account, (f"trakt.backlog.error.{exc.kind}", {}))
    else:
        items = stored["items"]
    keys = {frozenset(i["key"]) for i in items}
    return await _finish_backlog(request, account, keys, keys)
