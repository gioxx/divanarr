"""Cross-site request guard: unsafe methods must come from the app's own origin."""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_host(origin: str) -> str | None:
    """`host[:port]` of an Origin header, without the scheme's default port."""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"  # IPv6 literal, as it appears in the Host header
    if port is None or port == _DEFAULT_PORTS[parts.scheme]:
        return host
    return f"{host}:{port}"


def _request_host(host: str, scheme: str) -> str:
    host = host.strip().lower()
    default = _DEFAULT_PORTS.get(scheme)
    if default is not None and host.endswith(f":{default}"):
        return host[: -len(f":{default}")]
    return host


def is_cross_site(headers: Headers) -> bool:
    if headers.get("sec-fetch-site", "").lower() == "cross-site":
        return True
    origin = headers.get("origin")
    if origin is None:
        return False
    expected = _origin_host(origin)
    if expected is None:
        return True
    scheme = urlsplit(origin).scheme
    return _request_host(headers.get("host", ""), scheme) != expected


class SameOriginMiddleware:
    """Reject POST/PUT/PATCH/DELETE sent from another site with 403.

    Requests that carry neither `Origin` nor `Sec-Fetch-Site` (curl, scripts) pass.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in UNSAFE_METHODS
            and is_cross_site(Headers(scope=scope))
        ):
            response = PlainTextResponse("Cross-site request blocked", status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
