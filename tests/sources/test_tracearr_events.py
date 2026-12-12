import asyncio

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.sources.tracearr_events import TracearrEvents

BASE = "http://tracearr.example.local/api/v2/public"
URL = f"{BASE}/events"


def sse(*blocks: str) -> httpx.Response:
    body = "".join(block + "\n\n" for block in blocks)
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


STOPPED = 'data: {"type":"stream.stopped","data":{"id":"s1"}}'
STARTED = 'data: {"type":"stream.started","data":{"id":"s1"}}'


class Calls:
    def __init__(self) -> None:
        self.count = 0
        self.event = asyncio.Event()

    async def __call__(self) -> None:
        self.count += 1
        self.event.set()


class StopAfter:
    """Fake sleep: records delays and cancels the listener after `limit` sleeps."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if len(self.calls) >= self.limit:
            raise asyncio.CancelledError


def make(settings: Settings, on_stopped, sleep=asyncio.sleep, debounce_s: float = 0.05):
    client = httpx.AsyncClient(
        base_url=BASE, headers={"Authorization": "Bearer tracearr-key"}
    )
    return TracearrEvents(
        settings, on_stopped, client=client, sleep=sleep, debounce_s=debounce_s
    )


async def test_stream_stopped_triggers_debounced_callback_once(settings: Settings):
    calls = Calls()
    sleep = StopAfter(1)
    with respx.mock() as router:
        route = router.get(URL).mock(return_value=sse(STOPPED, STOPPED, STOPPED))
        listener = make(settings, calls, sleep=sleep)
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
        # Stream ended; wait for the debounce timer to fire.
        await asyncio.wait_for(calls.event.wait(), 2)
        await asyncio.sleep(0.15)
        assert calls.count == 1
        assert route.calls.last.request.headers["authorization"] == "Bearer tracearr-key"
    await listener.aclose()


async def test_other_events_ignored(settings: Settings):
    calls = Calls()
    body = "\n\n".join(
        [
            STARTED,
            ": keepalive comment",
            "data: not json",
            'data: {"type":"stream.updated"}',
            "data: [1, 2]",
        ]
    )
    with respx.mock() as router:
        router.get(URL).mock(return_value=sse(body))
        listener = make(settings, calls, sleep=StopAfter(1))
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
        await asyncio.sleep(0.15)
        assert calls.count == 0
    await listener.aclose()


async def test_event_field_and_multiline_data(settings: Settings):
    calls = Calls()
    with respx.mock() as router:
        router.get(URL).mock(
            return_value=sse(
                'event: stream.stopped\ndata: {"id":\ndata: "s1"}',
            )
        )
        listener = make(settings, calls, sleep=StopAfter(1))
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
        await asyncio.wait_for(calls.event.wait(), 2)
    await listener.aclose()


async def test_listener_reconnects_with_backoff(settings: Settings):
    sleep = StopAfter(3)
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[
                httpx.ConnectError("boom"),
                httpx.Response(503),
                httpx.ReadError("cut"),
                httpx.ConnectError("boom"),
            ]
        )
        listener = make(settings, Calls(), sleep=sleep)
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
    assert sleep.calls == [1, 2, 4]
    assert listener.connected is False
    await listener.aclose()


async def test_backoff_resets_after_events_and_connected_flag(settings: Settings):
    sleep = StopAfter(3)
    seen: list[bool] = []
    with respx.mock() as router:
        router.get(URL).mock(
            side_effect=[
                httpx.ConnectError("boom"),
                httpx.ConnectError("boom"),
                sse(STARTED),
                httpx.ConnectError("boom"),
            ]
        )
        listener = make(settings, Calls(), sleep=sleep)

        async def record(seconds: float) -> None:
            seen.append(listener.connected)
            await sleep(seconds)

        listener._sleep = record
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
    assert sleep.calls == [1, 2, 1]
    assert seen == [False, False, False]
    await listener.aclose()


async def test_callback_exception_is_logged_not_raised(settings: Settings, caplog):
    async def boom() -> None:
        raise RuntimeError("refresh failed")

    with respx.mock() as router:
        router.get(URL).mock(return_value=sse(STOPPED))
        listener = make(settings, boom, sleep=StopAfter(1))
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
        await asyncio.sleep(0.15)
    assert "refresh failed" in caplog.text or "on_stopped" in caplog.text
    assert "tracearr-key" not in caplog.text
    await listener.aclose()


async def test_cancel_stops_cleanly(settings: Settings):
    calls = Calls()
    with respx.mock() as router:
        router.get(URL).mock(side_effect=httpx.ConnectError("boom"))
        listener = make(settings, calls, sleep=asyncio.sleep)
        task = asyncio.create_task(listener.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await listener.aclose()
    assert calls.count == 0


async def test_aclose_cancels_pending_debounce(settings: Settings):
    calls = Calls()
    with respx.mock() as router:
        router.get(URL).mock(return_value=sse(STOPPED))
        listener = make(settings, calls, sleep=StopAfter(1), debounce_s=10)
        with pytest.raises(asyncio.CancelledError):
            await listener.run()
        await listener.aclose()
    await asyncio.sleep(0.05)
    assert calls.count == 0


async def test_aclose_cancels_every_running_callback(settings: Settings):
    started, cancelled = [], []
    release = asyncio.Event()

    async def slow() -> None:
        started.append(1)
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    listener = make(settings, slow, debounce_s=0.01)
    listener._schedule()
    await asyncio.sleep(0.05)  # the first refresh is under way
    listener._schedule()
    await asyncio.sleep(0.05)  # a second one, while the first still runs
    assert len(started) == 2
    await listener.aclose()
    await asyncio.sleep(0)
    assert len(cancelled) == 2
