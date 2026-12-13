"""Request helpers shared by every route: language, theme, HTMX detection, rendering."""

from __future__ import annotations

import hashlib
from functools import lru_cache, partial
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from divanarr import __version__, i18n, run_errors
from divanarr.catalog import build_catalog

Lang = Literal["it", "en"]
Theme = Literal["light", "dark", "system"]
THEMES: tuple[Theme, ...] = ("system", "light", "dark")

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def rebuild_catalog(app: FastAPI) -> None:
    """Rebuild the in-memory catalog from the app's current repo and people."""
    app.state.catalog = build_catalog(
        app.state.repo, app.state.people, library_sources=library_source_names(app)
    )


def library_source_names(app: FastAPI) -> list[str]:
    """Names of the active sources that report an inventory (Tracearr has none)."""
    return [
        s.name for s in getattr(app.state, "sources", []) if getattr(s, "library", None) is not None
    ]


HIDE_MISSING_KEY = "library.hide_missing"


def hide_missing(request: Request) -> bool:
    """Household switch: hide titles that left the media servers. On by default."""
    return bool(request.app.state.repo.kv_get(HIDE_MISSING_KEY, True))


def lang(request: Request) -> Lang:
    cookie = request.cookies.get("lang")
    if cookie in i18n.LANGS:
        return cookie
    accept = request.headers.get("accept-language", "").strip().lower()
    return "it" if accept.startswith("it") else "en"


def theme(request: Request) -> Theme:
    cookie = request.cookies.get("theme")
    return cookie if cookie in THEMES else "system"


def next_theme(current: Theme) -> Theme:
    return THEMES[(THEMES.index(current) + 1) % len(THEMES)]


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def source_errors(request: Request) -> list[tuple[str, str]]:
    runs = request.app.state.repo.last_runs()
    return [
        (name, run["error"] or "")
        for name, run in sorted(runs.items())
        if not run["ok"]
    ]


_STATIC = Path(__file__).parent / "static"
_ASSET_FILES = ("css/app.css", "js/app.js", "js/htmx.min.js", "js/theme.js")


@lru_cache(maxsize=1)
def asset_version() -> str:
    """Short hash of the served CSS/JS, so every deploy busts the week-long static cache."""
    digest = hashlib.sha256(__version__.encode())
    for name in _ASSET_FILES:
        path = _STATIC / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def render(
    request: Request, template: str, *, status_code: int = 200, **ctx
) -> HTMLResponse:
    current_lang = lang(request)
    current_theme = theme(request)
    state = request.app.state
    context = {
        "t": partial(i18n.t, current_lang),
        "fdate": partial(i18n.format_date, current_lang),
        "fnum": partial(i18n.format_number, current_lang),
        "ago": partial(i18n.relative_time, current_lang),
        "run_error": partial(run_errors.describe, current_lang),
        "trakt_error": partial(run_errors.describe_trakt, current_lang),
        "lang": current_lang,
        "theme": current_theme,
        "next_theme": next_theme(current_theme),
        "version": __version__,
        "asset_v": asset_version(),
        "nav_active": request.url.path.strip("/").split("/")[0],
        "last_refresh": state.repo.last_success_at(),
        "refreshing": state.refresher.running,
        "source_errors": source_errors(request),
        "links": state.links.list(),
    }
    context.update(ctx)
    return templates.TemplateResponse(request, template, context, status_code=status_code)
