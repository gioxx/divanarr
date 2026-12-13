"""The "Watched by all" page: movies and complete seasons every monitored person has seen."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from divanarr.web.deps import hide_missing, is_htmx, render, templates
from divanarr.web.text import fmt_duration, fmt_rating, fold

router = APIRouter()
TABS = ("movies", "seasons")

templates.env.filters["duration"] = fmt_duration
templates.env.filters["rating"] = fmt_rating


def _url(tab: str, q: str) -> str:
    params = {"tab": tab}
    if q:
        params["q"] = q
    return "/all?" + urlencode(params)


@router.get("/all", response_model=None)
def all_page(request: Request, tab: str = "movies", q: str = "") -> Response:
    state = request.app.state
    tab = tab if tab in TABS else "movies"
    q = q.strip()
    needle = fold(q)
    people = state.people.list()
    monitored = state.people.monitored()
    catalog = state.catalog

    hide = hide_missing(request)
    movies = catalog.movies_watched_by_all(monitored, in_library_only=hide)
    seasons = catalog.seasons_complete_for_all(monitored, in_library_only=hide)
    if needle:
        movies = [m for m in movies if needle in fold(m.title)]
        seasons = [s for s in seasons if needle in fold(s.show_title)]

    partial = is_htmx(request) and request.headers.get("hx-history-restore-request") != "true"
    names = {p.id: p.name for p in people}
    ctx = {
        "tab": tab,
        "partial": partial,
        "q": q,
        "movies": movies,
        "seasons": seasons,
        "tab_urls": {name: _url(name, q) for name in TABS},
        "people": people,
        "monitored": set(monitored),
        "monitored_count": len(monitored),
        "missing_names": [names[i] for i in catalog.people_without_facts(monitored) if i in names],
    }
    response: HTMLResponse = render(
        request, "partials/results.html" if partial else "all.html", **ctx
    )
    response.headers["Vary"] = "HX-Request"
    return response


@router.post("/all/people")
def set_people(
    request: Request, person_id: Annotated[list[int] | None, Form()] = None
) -> Response:
    request.app.state.people.set_monitored(person_id or [])
    if is_htmx(request):
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return RedirectResponse("/all", status_code=303)
