"""Source run errors: stored as stable codes, translated when a page shows them.

httpx messages carry the request URL, which maps the LAN, so they never reach
the database: a failed request is stored as `code:<kind>` (`code:http:<status>`
for an HTTP status). Other errors are app messages, kept with any URL replaced.
Free-text rows from older versions still display as they are.
"""

from __future__ import annotations

import re

import httpx

from divanarr import i18n

PREFIX = "code:"
UNREACHABLE = f"{PREFIX}unreachable"
TIMEOUT = f"{PREFIX}timeout"
NETWORK = f"{PREFIX}network"
# Details withheld, e.g. an older row that held a URL; the server log has the rest.
HIDDEN = f"{PREFIX}hidden"
MAX_LENGTH = 500
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"]+")
_SIMPLE = {UNREACHABLE: "unreachable", TIMEOUT: "timeout", NETWORK: "network", HIDDEN: "hidden"}

# Used by a migration and by restore: older rows with a URL in them are withheld.
HIDE_URL_ERRORS_SQL = f"UPDATE refresh_runs SET error = '{HIDDEN}' WHERE error LIKE '%://%'"


def safe_error(exc: BaseException) -> str:
    """The error to store for `exc`: a code for HTTP failures, never an upstream URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{PREFIX}http:{exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT
    if isinstance(exc, httpx.ConnectError):
        return UNREACHABLE
    if isinstance(exc, httpx.HTTPError):
        return NETWORK
    return _URL_RE.sub("<url>", str(exc))[:MAX_LENGTH]


def describe(lang: str, raw: str | None) -> str:
    """The text a page shows for a stored error, in `lang`."""
    if not raw:
        return ""
    if not raw.startswith(PREFIX):
        return raw
    if raw in _SIMPLE:
        return i18n.t(lang, f"run.error.{_SIMPLE[raw]}")
    status = raw.removeprefix(f"{PREFIX}http:")
    if status != raw and status.isascii() and status.isdigit():
        return i18n.t(lang, "run.error.http", code=status)
    return i18n.t(lang, "run.error.hidden")
