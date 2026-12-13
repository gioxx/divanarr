"""Shell-level routes: health, root redirect, refresh, status chip, poster proxy, prefs."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from divanarr import __version__, i18n
from divanarr.posters import PLACEHOLDER_TYPE
from divanarr.web.deps import THEMES, is_htmx, render

logger = logging.getLogger("divanarr.web")
router = APIRouter()

COOKIE_MAX_AGE = 365 * 24 * 3600
POSTER_HEADERS = {
    "Cache-Control": "public, max-age=86400",
    "X-Content-Type-Options": "nosniff",
}
# The placeholder stands in for a failed fetch: let the browser retry next time.
PLACEHOLDER_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@router.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/all", status_code=307)


def _log_refresh_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("manual refresh failed", exc_info=task.exception())


@router.post("/refresh")
async def refresh(request: Request) -> Response:
    state = request.app.state
    if not state.refresher.running:
        task = asyncio.create_task(state.refresher.run())
        state.tasks.add(task)
        task.add_done_callback(state.tasks.discard)
        task.add_done_callback(_log_refresh_failure)
    if is_htmx(request):
        # The task has not taken the refresher lock yet: show it as running now.
        return render(request, "_status_chip.html", status_code=202, refreshing=True)
    return Response(status_code=202)


@router.get("/status-chip")
def status_chip(request: Request) -> Response:
    return render(request, "_status_chip.html")


@router.get("/poster")
async def poster(request: Request, r: str | None = None) -> Response:
    if not r:
        return JSONResponse({"detail": "missing r"}, status_code=400)
    content, media_type = await request.app.state.posters.get(r)
    headers = PLACEHOLDER_HEADERS if media_type == PLACEHOLDER_TYPE else POSTER_HEADERS
    return Response(content, media_type=media_type, headers=headers)


def _same_origin_path(request: Request) -> str:
    """Path+query of a Referer on this host; anything else falls back to /all."""
    parts = urlsplit(request.headers.get("referer", ""))
    path = parts.path
    if (
        parts.scheme in ("http", "https")
        and parts.netloc == request.headers.get("host")
        and path.startswith("/")
        and not path.startswith("//")
        and "\\" not in path
    ):
        return path + (f"?{parts.query}" if parts.query else "")
    return "/all"


@router.post("/prefs")
def prefs(
    request: Request,
    theme: str | None = Form(None),
    lang: str | None = Form(None),
) -> Response:
    updates = {}
    if theme is not None:
        updates["theme"] = theme
    if lang is not None:
        updates["lang"] = lang
    valid = {"theme": THEMES, "lang": i18n.LANGS}
    if not updates or any(value not in valid[key] for key, value in updates.items()):
        return JSONResponse({"detail": "invalid preference"}, status_code=400)
    if is_htmx(request):
        response = Response(status_code=204, headers={"HX-Refresh": "true"})
    else:
        response = RedirectResponse(_same_origin_path(request), status_code=303)
    for key, value in updates.items():
        response.set_cookie(key, value, max_age=COOKIE_MAX_AGE, samesite="lax", httponly=True)
    return response
