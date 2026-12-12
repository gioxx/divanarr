from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from divanarr.config import Settings

logger = logging.getLogger("divanarr.trakt")

MAX_SLEEP_SECONDS = 120
DEFAULT_BACKOFF_SECONDS = 10
POST_SPACING_SECONDS = 1.0
HISTORY_PAGE_SIZE = 1000
MAX_HISTORY_PAGES = 50
REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"

ErrorKind = Literal["auth", "rate", "server", "network", "bad_request", "history_too_large"]
DeviceState = Literal["pending", "slow_down", "expired", "denied"]
_POLL_STATES: dict[int, DeviceState] = {
    400: "pending",
    429: "slow_down",
    410: "expired",
    418: "denied",
}


@dataclass
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: datetime

    def __repr__(self) -> str:
        return f"Tokens(expires_at={self.expires_at!r})"


class TraktError(Exception):
    """Carries only the failure kind and HTTP status, never secrets or bodies."""

    def __init__(self, kind: ErrorKind, status: int | None = None) -> None:
        super().__init__(kind, status)
        self.kind = kind
        self.status = status

    def __str__(self) -> str:
        return f"Trakt {self.kind} error (status {self.status})"


def _kind(status: int) -> ErrorKind:
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate"
    if status >= 500:
        return "server"
    return "bad_request"


def _retry_after(headers: Mapping[str, str]) -> float:
    try:
        wait = float(headers["retry-after"])
    except (KeyError, ValueError):
        wait = DEFAULT_BACKOFF_SECONDS
    return min(max(wait, 0), MAX_SLEEP_SECONDS)


def _tokens_from(body: Mapping[str, Any]) -> Tokens:
    try:
        expires_in = int(body["expires_in"])
        if body.get("created_at") is not None:
            start = datetime.fromtimestamp(float(body["created_at"]), UTC)
        else:
            start = datetime.now(UTC)
        return Tokens(
            str(body["access_token"]),
            str(body["refresh_token"]),
            start + timedelta(seconds=expires_in),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise TraktError("bad_request") from exc


class TraktClient:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._clock = clock
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=settings.http_timeout)
        self._last_post: dict[str, float] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self, tokens: Tokens | None) -> dict[str, str]:
        headers = {
            "trakt-api-version": "2",
            "trakt-api-key": self._settings.trakt_client_id or "",
            "Content-Type": "application/json",
        }
        if tokens is not None:
            headers["Authorization"] = f"Bearer {tokens.access_token}"
        return headers

    async def _send(
        self,
        method: str,
        path: str,
        tokens: Tokens | None,
        *,
        json: Any = None,
        params: Mapping[str, str | int] | None = None,
        accept: tuple[int, ...] = (),
    ) -> httpx.Response:
        """One request, retried once on 429. Statuses in `accept` are returned as is."""
        url = f"{self._settings.trakt_api_url}{path}"
        for attempt in (0, 1):
            try:
                resp = await self._client.request(
                    method, url, headers=self._headers(tokens), json=json, params=params
                )
            except httpx.HTTPError as exc:
                raise TraktError("network") from exc
            if resp.status_code == 429 and attempt == 0 and 429 not in accept:
                await self._sleep(_retry_after(resp.headers))
                continue
            break
        if resp.is_success or resp.status_code in accept:
            return resp
        raise TraktError(_kind(resp.status_code), resp.status_code)

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError as exc:
            raise TraktError("bad_request", resp.status_code) from exc

    async def start_device(self) -> dict[str, Any]:
        resp = await self._send(
            "POST", "/oauth/device/code", None, json={"client_id": self._settings.trakt_client_id}
        )
        return self._json(resp)

    async def poll_device(self, device_code: str) -> DeviceState | Tokens:
        resp = await self._send(
            "POST",
            "/oauth/device/token",
            None,
            json={
                "code": device_code,
                "client_id": self._settings.trakt_client_id,
                "client_secret": self._settings.trakt_client_secret,
            },
            accept=tuple(_POLL_STATES),
        )
        if resp.status_code in _POLL_STATES:
            return _POLL_STATES[resp.status_code]
        return _tokens_from(self._json(resp))

    async def refresh(self, tokens: Tokens) -> Tokens:
        resp = await self._send(
            "POST",
            "/oauth/token",
            None,
            json={
                "refresh_token": tokens.refresh_token,
                "grant_type": "refresh_token",
                "client_id": self._settings.trakt_client_id,
                "client_secret": self._settings.trakt_client_secret,
                "redirect_uri": REDIRECT_URI,
            },
        )
        return _tokens_from(self._json(resp))

    async def username(self, tokens: Tokens) -> str:
        resp = await self._send("GET", "/users/settings", tokens)
        try:
            return str(self._json(resp)["user"]["username"])
        except (KeyError, TypeError) as exc:
            raise TraktError("bad_request", resp.status_code) from exc

    async def add_history(self, tokens: Tokens, payload: dict[str, Any]) -> dict[str, Any]:
        key = tokens.access_token
        last = self._last_post.get(key)
        if last is not None:
            wait = POST_SPACING_SECONDS - (self._clock() - last)
            if wait > 0:
                await self._sleep(wait)
        try:
            resp = await self._send("POST", "/sync/history", tokens, json=payload)
        finally:
            self._last_post[key] = self._clock()
        return self._json(resp)

    async def history(
        self,
        tokens: Tokens,
        kind: Literal["movies", "episodes"],
        start_at: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """The whole history from `start_at` on; never truncated.

        More than `MAX_HISTORY_PAGES` pages raises `history_too_large`.
        """
        params: dict[str, Any] = {"limit": HISTORY_PAGE_SIZE}
        if start_at is not None:
            params["start_at"] = start_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows: list[dict[str, Any]] = []
        page, page_count = 1, 1
        while page <= page_count:
            resp = await self._send(
                "GET", f"/sync/history/{kind}", tokens, params={"page": page, **params}
            )
            rows.extend(self._json(resp))
            try:
                page_count = int(resp.headers["x-pagination-page-count"])
            except (KeyError, ValueError):
                page_count = 1
            if page_count > MAX_HISTORY_PAGES:
                raise TraktError("history_too_large")
            page += 1
        return rows
