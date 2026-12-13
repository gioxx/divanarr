"""FastAPI application factory: wires storage, sources, refresher and poster cache."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from divanarr import __version__
from divanarr.config import Settings
from divanarr.db import Repo, connect, migrate
from divanarr.links import LinksService
from divanarr.people import PeopleService
from divanarr.posters import PosterCache
from divanarr.refresh import Refresher
from divanarr.sources import Source, build_sources
from divanarr.sources.tracearr_events import TracearrEvents
from divanarr.trakt.client import TraktClient
from divanarr.trakt.store import TokenKeeper, TraktStore
from divanarr.trakt.sync import TraktSyncer
from divanarr.web import routes_all, routes_history, routes_misc, routes_settings, routes_trakt
from divanarr.web.deps import rebuild_catalog
from divanarr.web.hosts import IPHostOnlyMiddleware
from divanarr.web.origin import SameOriginMiddleware
from divanarr.web.security import SecurityHeadersMiddleware, server_error_handler

logger = logging.getLogger("divanarr.web")
STATIC_DIR = Path(__file__).parent / "static"
# CSS/JS URLs carry ?v=<version>; fonts and images never change in place.
STATIC_CACHE_CONTROL = "public, max-age=604800"


class CachedStaticFiles(StaticFiles):
    """`StaticFiles` with a one-week browser cache on every file it serves."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = STATIC_CACHE_CONTROL
        return response


async def _sync_trakt(app: FastAPI) -> None:
    """Run Trakt syncs until no refresh asked for another one meanwhile."""
    state = app.state
    while True:
        state.trakt_rerun = False
        try:
            await state.trakt_syncer.run()
        except Exception:
            logger.exception("trakt sync failed")
        if not state.trakt_rerun:
            return


def _after_refresh(app: FastAPI) -> None:
    """Rebuild the catalog, then sync Trakt in the background when it is configured.

    At most one sync task exists: a refresh that ends while one is running only
    asks it to run once more.
    """
    rebuild_catalog(app)
    state = app.state
    if state.trakt_syncer is None:
        return
    if state.trakt_task is not None and not state.trakt_task.done():
        state.trakt_rerun = True
        return
    task = asyncio.get_running_loop().create_task(_sync_trakt(app))
    state.trakt_task = task
    state.tasks.add(task)
    task.add_done_callback(state.tasks.discard)


def create_app(
    settings: Settings,
    *,
    sources: list[Source] | None = None,
    start_background: bool = True,
) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_sources = build_sources(settings) if sources is None else sources
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        conn = connect(settings.data_dir / "divanarr.db")
        migrate(conn)
        repo = Repo(conn)
        people = PeopleService(repo)

        state = app.state
        state.settings = settings
        state.conn = conn
        state.repo = repo
        state.people = people
        state.links = LinksService(repo)
        state.tasks = set()
        state.sources = active_sources
        state.trakt_client = None
        state.trakt_store = None
        state.trakt_keeper = None
        state.trakt_syncer = None
        state.trakt_task = None
        state.trakt_rerun = False
        if settings.has_trakt:
            state.trakt_client = TraktClient(settings)
            state.trakt_store = TraktStore(repo)
            state.trakt_keeper = TokenKeeper(state.trakt_store, state.trakt_client)
            state.trakt_syncer = TraktSyncer(
                repo, state.trakt_store, state.trakt_keeper, state.trakt_client, people, settings
            )
        rebuild_catalog(app)
        state.refresher = Refresher(
            repo, people, active_sources, on_done=lambda: _after_refresh(app)
        )
        state.posters = PosterCache(settings)
        state.tracearr_events = None
        if settings.has_tracearr and settings.trakt_events:

            async def on_stopped() -> None:
                await state.refresher.run()  # read at call time: a restore may rebind it

            state.tracearr_events = TracearrEvents(settings, on_stopped)
        if start_background:
            if state.tracearr_events is not None:
                state.tasks.add(asyncio.create_task(state.tracearr_events.run()))
            state.tasks.add(asyncio.create_task(state.refresher.loop(settings.refresh_minutes)))
        try:
            yield
        finally:
            for task in list(state.tasks):
                task.cancel()
            for task in list(state.tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            # Before the sources close: a refresh it started must not use them.
            if state.tracearr_events is not None:
                await state.tracearr_events.aclose()
            for source in active_sources:
                try:
                    await source.aclose()
                except Exception:
                    logger.exception("closing source %s failed", source.name)
            await state.posters.aclose()
            if state.trakt_client is not None:
                await state.trakt_client.aclose()
            with state.repo.lock:
                state.conn.close()

    app = FastAPI(
        title="Divanarr", version=__version__, lifespan=lifespan,
        # No public API: the schema and docs pages would only map the routes.
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.add_middleware(SameOriginMiddleware)
    if settings.allowed_hosts:
        # DNS rebinding guard: a request whose Host is not listed never reaches the app.
        # Loopback stays allowed for the container healthcheck.
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=[*settings.allowed_hosts, "localhost", "127.0.0.1"],
            www_redirect=False,
        )
    else:
        # The safe default: IP literals and localhost only, so a rebound name never gets in.
        logger.info(
            "ALLOWED_HOSTS is empty: answering only IP addresses and localhost. "
            "To reach Divanarr by name, list the name in ALLOWED_HOSTS."
        )
        app.add_middleware(IPHostOnlyMiddleware)
    # Added last so it wraps everything, the 403s of SameOriginMiddleware included.
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_exception_handler(Exception, server_error_handler)
    app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(routes_misc.router)
    app.include_router(routes_all.router)
    app.include_router(routes_history.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_trakt.router)
    return app
