"""Tracearr SSE listener: a stopped stream schedules an early refresh (debounced)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from divanarr.config import Settings

logger = logging.getLogger("divanarr.sources.tracearr_events")

EVENTS_PATH = "/events"
STOPPED_TYPE = "stream.stopped"
INITIAL_BACKOFF_SECONDS = 1
MAX_BACKOFF_SECONDS = 60
DEFAULT_DEBOUNCE_SECONDS = 90
# Connect/write/pool use 10 s; the stream may stay quiet for as long as it likes.
STREAM_TIMEOUT = httpx.Timeout(10.0, read=None)


def _parse_data(data: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(data)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


class TracearrEvents:
    def __init__(
        self,
        settings: Settings,
        on_stopped: Callable[[], Awaitable[None]],
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        debounce_s: float = DEFAULT_DEBOUNCE_SECONDS,
    ) -> None:
        self._on_stopped = on_stopped
        self._sleep = sleep
        self._debounce_s = debounce_s
        self._owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                base_url=f"{settings.tracearr_url}/api/v2/public",
                headers={"Authorization": f"Bearer {settings.tracearr_apikey}"},
                timeout=STREAM_TIMEOUT,
            )
        self._client = client
        self._pending: asyncio.Task[None] | None = None  # waiting out the debounce
        # Inside on_stopped: past the debounce, a later stop never cancels them,
        # so several may run at once. Kept here so aclose() can cancel them all.
        self._running: set[asyncio.Task[None]] = set()
        self._connected = False

    @property
    def connected(self) -> bool:
        """True while the event stream is open (after the HTTP 200)."""
        return self._connected

    async def aclose(self) -> None:
        self._cancel_pending()
        running = list(self._running)
        for task in running:
            task.cancel()
        for task in running:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._running.clear()
        if self._owns_client:
            await self._client.aclose()

    async def run(self) -> None:
        """Listen until cancelled, reconnecting with backoff 1, 2, 4 ... 60 s.

        The backoff resets after a connection that received at least one event.
        """
        delay = INITIAL_BACKOFF_SECONDS
        while True:
            got_event = False
            try:
                async for _ in self._events():
                    got_event = True
            except httpx.HTTPError as exc:
                logger.warning("tracearr event stream error: %s", type(exc).__name__)
            else:
                logger.info("tracearr event stream closed by server")
            if got_event:
                delay = INITIAL_BACKOFF_SECONDS
            await self._sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF_SECONDS)

    async def _events(self):
        """Yield each parsed SSE event type; also schedule a refresh on stream.stopped."""
        try:
            async with self._client.stream("GET", EVENTS_PATH, timeout=STREAM_TIMEOUT) as resp:
                resp.raise_for_status()
                self._connected = True
                event_name: str | None = None
                data_lines: list[str] = []
                async for line in resp.aiter_lines():
                    if line == "":
                        kind = self._dispatch(event_name, data_lines)
                        event_name, data_lines = None, []
                        if kind is not None:
                            yield kind
                    elif line.startswith(":"):
                        continue
                    else:
                        field, _, value = line.partition(":")
                        value = value.removeprefix(" ")
                        if field == "event":
                            event_name = value
                        elif field == "data":
                            data_lines.append(value)
        finally:
            self._connected = False

    def _dispatch(self, event_name: str | None, data_lines: list[str]) -> str | None:
        if not data_lines and not event_name:
            return None
        payload = _parse_data("\n".join(data_lines)) if data_lines else None
        if payload is None:
            return None
        kind = event_name or payload.get("type")
        if not isinstance(kind, str):
            return None
        if kind == STOPPED_TYPE:
            self._schedule()
        return kind

    def _cancel_pending(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.cancel()
        self._pending = None

    def _schedule(self) -> None:
        self._cancel_pending()
        self._pending = asyncio.get_running_loop().create_task(self._fire())

    async def _fire(self) -> None:
        await asyncio.sleep(self._debounce_s)
        # Past the debounce: a later stop must not cancel a refresh already under way.
        task = asyncio.current_task()
        if task is not None:
            self._running.add(task)
            task.add_done_callback(self._running.discard)
        self._pending = None
        try:
            await self._on_stopped()
        except Exception:
            logger.exception("early refresh after stopped stream failed")
