from dataclasses import replace

from fastapi.testclient import TestClient

from divanarr.config import Settings
from divanarr.web.app import create_app


def test_listener_built_only_with_tracearr_and_events(settings: Settings):
    with TestClient(create_app(settings, sources=[], start_background=False)) as client:
        assert client.app.state.tracearr_events is not None
    off = replace(settings, trakt_events=False)
    with TestClient(create_app(off, sources=[], start_background=False)) as client:
        assert client.app.state.tracearr_events is None
    bare = replace(settings, tracearr_url=None, tracearr_apikey=None)
    with TestClient(create_app(bare, sources=[], start_background=False)) as client:
        assert client.app.state.tracearr_events is None


async def test_on_stopped_reads_refresher_at_call_time(settings: Settings):
    app = create_app(settings, sources=[], start_background=False)
    async with app.router.lifespan_context(app):
        calls = []

        class Fake:
            async def run(self):
                calls.append(1)

        app.state.refresher = Fake()
        await app.state.tracearr_events._on_stopped()
    assert calls == [1]


async def test_shutdown_closes_the_listener_before_the_sources(settings: Settings):
    order: list[str] = []

    class Source:
        name = "jellyfin"

        async def aclose(self) -> None:
            order.append("source")

    app = create_app(settings, sources=[Source()], start_background=False)
    async with app.router.lifespan_context(app):
        events = app.state.tracearr_events
        original = events.aclose

        async def spy() -> None:
            order.append("events")
            await original()

        events.aclose = spy
    assert order == ["events", "source"]
