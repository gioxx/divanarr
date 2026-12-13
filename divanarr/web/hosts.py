"""Default Host guard against DNS rebinding when ALLOWED_HOSTS is empty.

A rebinding attack reaches the app under the attacker's own domain name. With no
names configured, only IP literals (IPv4, or IPv6 in brackets, with or without a
port) and `localhost` are answered, which every LAN setup and the container
healthcheck use; any other name gets a 400 before it reaches the app.
"""

from __future__ import annotations

import ipaddress

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK_NAMES = frozenset({"localhost"})


def _valid_port(port: str) -> bool:
    return port.isascii() and port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535


def is_ip_or_localhost(host: str) -> bool:
    """True for an IP-literal or `localhost` Host header value, optionally with a port."""
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        literal, rest = host[1:end], host[end + 1:]
        if "%" in literal:  # a zone id names a local interface, never a served address
            return False
        if rest and not (rest.startswith(":") and _valid_port(rest[1:])):
            return False
        try:
            return isinstance(ipaddress.ip_address(literal), ipaddress.IPv6Address)
        except ValueError:
            return False
    name, sep, port = host.partition(":")
    if sep and not _valid_port(port):
        return False
    if name.lower() in LOOPBACK_NAMES:
        return True
    try:
        return isinstance(ipaddress.ip_address(name), ipaddress.IPv4Address)
    except ValueError:
        return False


class IPHostOnlyMiddleware:
    """Answer only IP-literal and localhost Host headers; 400 for any name."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = Headers(scope=scope).get("host", "")
        if is_ip_or_localhost(host):
            await self.app(scope, receive, send)
            return
        response = PlainTextResponse("Invalid host header", status_code=400)
        await response(scope, receive, send)
