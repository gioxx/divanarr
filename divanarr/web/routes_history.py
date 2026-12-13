"""Per-person watch history and the episode list of one show."""

from __future__ import annotations

from itertools import groupby
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from divanarr.web.deps import hide_missing, is_htmx, render
from divanarr.web.text import fold

router = APIRouter()
KINDS = ("all", "movie", "show")


def _url(person_id: int | None, kind: str, q: str) -> str:
    params: dict[str, str] = {}
    if person_id is not None:
        params["person"] = str(person_id)
    if kind != "all":
        params["kind"] = kind
    if q:
        params["q"] = q
    return "/history" + ("?" + urlencode(params) if params else "")


def _person_or_404(request: Request, raw: str | int):
    people = request.app.state.people.list()
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404) from None
    person = next((p for p in people if p.id == wanted), None)
    if person is None:
        raise HTTPException(status_code=404)
    return person


@router.get("/history", response_model=None)
def history_page(
    request: Request, person: str = "", kind: str = "all", q: str = ""
) -> Response:
    state = request.app.state
    people = state.people.list()
    kind = kind if kind in KINDS else "all"
    q = q.strip()
    current = _person_or_404(request, person) if person else (people[0] if people else None)

    hide = hide_missing(request)
    all_items = state.catalog.history(current.id, in_library_only=hide) if current else []
    items = [i for i in all_items if kind == "all" or i.kind == kind]
    needle = fold(q)
    if needle:
        items = [i for i in items if needle in fold(i.title)]

    partial = is_htmx(request) and request.headers.get("hx-history-restore-request") != "true"
    person_id = current.id if current else None
    ctx = {
        "partial": partial,
        "people": people,
        "person": current,
        "kind": kind,
        "q": q,
        "items": items,
        "has_history": bool(all_items),
        "kind_urls": {k: _url(person_id, k, q) for k in KINDS},
    }
    response: HTMLResponse = render(
        request, "partials/history_list.html" if partial else "history.html", **ctx
    )
    response.headers["Vary"] = "HX-Request"
    return response


@router.get("/history/{person_id}/show/{show_title_id:path}", response_model=None)
def show_page(request: Request, person_id: int, show_title_id: str) -> Response:
    person = _person_or_404(request, person_id)
    catalog = request.app.state.catalog
    hide = hide_missing(request)
    episodes = catalog.show_episodes(person.id, show_title_id, in_library_only=hide)
    if not episodes:
        raise HTTPException(status_code=404)
    item = next((i for i in catalog.history(person.id, in_library_only=hide)
                 if i.kind == "show" and i.title_id == show_title_id), None)
    seasons = [(season, list(rows)) for season, rows in groupby(episodes, key=lambda e: e.season)]
    return render(
        request,
        "show.html",
        person=person,
        show=item,
        seasons=seasons,
        episode_count=len(episodes),
        back_url=_url(person.id, "all", ""),
    )
