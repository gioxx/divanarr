"""FastAPI application factory: wires storage, sources, refresher and poster cache."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from divanarr import __version__
from divanarr.config import Settings
from divanarr.db import Repo, connect, migrate
from divanarr.people import PeopleService
from divanarr.posters import PosterCache
from divanarr.refresh import Refresher
from divanarr.sources import Source, build_sources
from divanarr.web import routes_all, routes_history, routes_misc, routes_settings
from divanarr.web.deps import rebuild_catalog
from divanarr.web.origin import SameOriginMiddleware

logger = logging.getLogger("divanarr.web")
STATIC_DIR = Path(__file__).parent / "static"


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
        rebuild_catalog(app)
        state.refresher = Refresher(
            repo, people, active_sources, on_done=lambda: rebuild_catalog(app)
        )
        state.posters = PosterCache(settings)
        state.tasks = set()
        if start_background:
            state.tasks.add(asyncio.create_task(state.refresher.loop(settings.refresh_minutes)))
        try:
            yield
        finally:
            for task in list(state.tasks):
                task.cancel()
            for task in list(state.tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            for source in active_sources:
                try:
                    await source.aclose()
                except Exception:
                    logger.exception("closing source %s failed", source.name)
            await state.posters.aclose()
            with state.repo.lock:
                state.conn.close()

    app = FastAPI(title="Divanarr", version=__version__, lifespan=lifespan)
    app.add_middleware(SameOriginMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(routes_misc.router)
    app.include_router(routes_all.router)
    app.include_router(routes_history.router)
    app.include_router(routes_settings.router)
    return app
