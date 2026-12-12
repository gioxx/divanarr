from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from divanarr.config import Settings
from divanarr.trakt.client import Tokens, TraktClient, TraktError

API = "https://trakt.example.local"
ACCESS = "access-secret-123"
TOKENS = Tokens(ACCESS, "refresh-secret-456", datetime(2030, 1, 1, tzinfo=UTC))


@pytest.fixture
def tsettings(settings: Settings) -> Settings:
    return replace(
        settings, trakt_client_id="cid", trakt_client_secret="csecret", trakt_api_url=API
    )


class FakeSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(tsettings: Settings, sleep=None, clock=None) -> TraktClient:
    return TraktClient(
        tsettings,
        client=httpx.AsyncClient(),
        sleep=sleep or FakeSleep(),
        clock=clock or FakeClock(),
    )


async def test_headers_sent(tsettings: Settings):
    with respx.mock() as router:
        route = router.get(f"{API}/users/settings").mock(
            return_value=httpx.Response(200, json={"user": {"username": "alice"}})
        )
        assert await make(tsettings).username(TOKENS) == "alice"
    sent = route.calls.last.request.headers
    assert sent["trakt-api-version"] == "2"
    assert sent["trakt-api-key"] == "cid"
    assert sent["authorization"] == f"Bearer {ACCESS}"


async def test_start_device_posts_client_id(tsettings: Settings):
    body = {"device_code": "d", "user_code": "U", "verification_url": "v", "expires_in": 600, "interval": 5}
    with respx.mock() as router:
        route = router.post(f"{API}/oauth/device/code").mock(return_value=httpx.Response(200, json=body))
        assert await make(tsettings).start_device() == body
    import json

    assert json.loads(route.calls.last.request.content) == {"client_id": "cid"}


@pytest.mark.parametrize(
    ("status", "expected"),
    [(400, "pending"), (429, "slow_down"), (410, "expired"), (418, "denied")],
)
async def test_poll_device_maps_statuses(tsettings: Settings, status: int, expected: str):
    with respx.mock() as router:
        router.post(f"{API}/oauth/device/token").mock(return_value=httpx.Response(status))
        assert await make(tsettings).poll_device("dev") == expected


async def test_poll_device_200_returns_tokens(tsettings: Settings):
    now = datetime.now(UTC)
    with respx.mock() as router:
        route = router.post(f"{API}/oauth/device/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "a", "refresh_token": "r", "expires_in": 7200}
            )
        )
        result = await make(tsettings).poll_device("dev")
    assert isinstance(result, Tokens)
    assert (result.access_token, result.refresh_token) == ("a", "r")
    assert abs((result.expires_at - now) - timedelta(seconds=7200)) < timedelta(seconds=5)
    import json

    assert json.loads(route.calls.last.request.content) == {
        "code": "dev",
        "client_id": "cid",
        "client_secret": "csecret",
    }


async def test_tokens_use_created_at_when_given(tsettings: Settings):
    with respx.mock() as router:
        router.post(f"{API}/oauth/device/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "a",
                    "refresh_token": "r",
                    "expires_in": 100,
                    "created_at": 1_700_000_000,
                },
            )
        )
        result = await make(tsettings).poll_device("dev")
    assert result.expires_at == datetime.fromtimestamp(1_700_000_100, UTC)


async def test_refresh_posts_grant(tsettings: Settings):
    import json

    with respx.mock() as router:
        route = router.post(f"{API}/oauth/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}
            )
        )
        result = await make(tsettings).refresh(TOKENS)
    assert result.access_token == "a2" and result.refresh_token == "r2"
    assert json.loads(route.calls.last.request.content) == {
        "refresh_token": TOKENS.refresh_token,
        "grant_type": "refresh_token",
        "client_id": "cid",
        "client_secret": "csecret",
        "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
    }


async def test_add_history_retries_once_on_429_with_capped_retry_after(tsettings: Settings):
    sleep = FakeSleep()
    ok = {"added": {"movies": 1}, "not_found": {"movies": []}}
    with respx.mock() as router:
        route = router.post(f"{API}/sync/history").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "999"}),
                httpx.Response(201, json=ok),
            ]
        )
        assert await make(tsettings, sleep=sleep).add_history(TOKENS, {"movies": []}) == ok
    assert route.call_count == 2
    assert sleep.calls == [120]


async def test_add_history_second_429_raises_rate(tsettings: Settings):
    with respx.mock() as router:
        router.post(f"{API}/sync/history").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "1"})
        )
        with pytest.raises(TraktError) as exc:
            await make(tsettings).add_history(TOKENS, {})
    assert exc.value.kind == "rate" and exc.value.status == 429


async def test_add_history_401_raises_auth(tsettings: Settings):
    with respx.mock() as router:
        router.post(f"{API}/sync/history").mock(return_value=httpx.Response(401))
        with pytest.raises(TraktError) as exc:
            await make(tsettings).add_history(TOKENS, {})
    assert exc.value.kind == "auth" and exc.value.status == 401


async def test_posts_spaced_one_second_per_token(tsettings: Settings):
    sleep, clock = FakeSleep(), FakeClock()
    other = Tokens("other-access", "r", TOKENS.expires_at)
    with respx.mock() as router:
        router.post(f"{API}/sync/history").mock(return_value=httpx.Response(201, json={}))
        client = make(tsettings, sleep=sleep, clock=clock)
        await client.add_history(TOKENS, {})
        await client.add_history(other, {})
        assert sleep.calls == []
        clock.now += 0.25
        await client.add_history(TOKENS, {})
        assert sleep.calls == [pytest.approx(0.75)]
        clock.now += 5
        await client.add_history(TOKENS, {})
        assert len(sleep.calls) == 1


async def test_watched_lists_are_read_whole(tsettings: Settings):
    rows = [{"plays": 1, "movie": {"ids": {"tmdb": n}}} for n in range(3)]
    with respx.mock() as router:
        movies = router.get(f"{API}/sync/watched/movies").mock(
            return_value=httpx.Response(200, json=rows, headers={"X-Pagination-Page-Count": "9"})
        )
        shows = router.get(f"{API}/sync/watched/shows").mock(return_value=httpx.Response(200, json=[]))
        client = make(tsettings)
        assert await client.watched(TOKENS, "movies") == rows
        assert await client.watched(TOKENS, "shows") == []
    assert movies.call_count == 1 and shows.call_count == 1  # unpaged
    assert movies.calls.last.request.headers["authorization"] == f"Bearer {ACCESS}"
    assert "page" not in movies.calls.last.request.url.params


async def test_watched_maps_errors(tsettings: Settings):
    with respx.mock() as router:
        router.get(f"{API}/sync/watched/shows").mock(return_value=httpx.Response(503, text="x"))
        with pytest.raises(TraktError) as err:
            await make(tsettings).watched(TOKENS, "shows")
    assert (err.value.kind, err.value.status) == ("server", 503)


async def test_secrets_not_in_error_text(tsettings: Settings):
    with respx.mock() as router:
        router.post(f"{API}/sync/history").mock(
            return_value=httpx.Response(500, text=f"boom {ACCESS} csecret")
        )
        with pytest.raises(TraktError) as exc:
            await make(tsettings).add_history(TOKENS, {})
    text = str(exc.value) + repr(exc.value)
    assert exc.value.kind == "server" and exc.value.status == 500
    for secret in (ACCESS, "csecret", TOKENS.refresh_token, "boom"):
        assert secret not in text


async def test_network_error_kind(tsettings: Settings):
    with respx.mock() as router:
        router.get(f"{API}/users/settings").mock(side_effect=httpx.ConnectError("nope"))
        with pytest.raises(TraktError) as exc:
            await make(tsettings).username(TOKENS)
    assert exc.value.kind == "network" and exc.value.status is None


async def test_aclose_only_closes_own_client(tsettings: Settings):
    injected = httpx.AsyncClient()
    await TraktClient(tsettings, client=injected).aclose()
    assert not injected.is_closed
    await injected.aclose()
    own = TraktClient(tsettings)
    await own.aclose()
    assert own._client.is_closed
