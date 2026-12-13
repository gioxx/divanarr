"""Browser hardening headers added to every HTTP response."""

from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Every asset is served from /static and posters from /poster, so nothing needs
# another origin. No HSTS: the app is plain HTTP on the LAN; a TLS proxy sets it.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    # The non-JS POST /prefs redirect reads a same-origin Referer.
    ("Referrer-Policy", "same-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)

# Pages and HTMX partials are per-user and live; /static and /poster set their own.
DEFAULT_CACHE_CONTROL = "no-store"


async def server_error_handler(request: Request, exc: Exception) -> PlainTextResponse:
    """Generic 500 carrying the security headers.

    Starlette's ServerErrorMiddleware sits outside user middleware, so without this
    an unhandled exception would reach the browser without them.
    """
    headers = dict(SECURITY_HEADERS)
    headers["Cache-Control"] = DEFAULT_CACHE_CONTROL
    return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)


class SecurityHeadersMiddleware:
    """Add `SECURITY_HEADERS` (and no-store caching) to each response, keeping any a route set."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    if name not in headers:
                        headers[name] = value
                if "Cache-Control" not in headers:
                    headers["Cache-Control"] = DEFAULT_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_with_headers)
