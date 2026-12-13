import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from divanarr.web.security import (
    SECURITY_HEADERS,
    SecurityHeadersMiddleware,
    server_error_handler,
)

_WEB = Path(__file__).parent.parent.parent / "divanarr" / "web"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; "
    "form-action 'self'; frame-ancestors 'none'"
)
EXPECTED = {
    "content-security-policy": CSP,
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=(), interest-cohort=()",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
}


def _assert_security_headers(response) -> None:
    for name, value in EXPECTED.items():
        assert response.headers.get(name) == value, (name, response.request.url)
    assert "strict-transport-security" not in response.headers


def test_security_header_values_are_the_documented_ones() -> None:
    assert {k.lower(): v for k, v in SECURITY_HEADERS} == EXPECTED


def test_html_pages_carry_security_headers(client: TestClient) -> None:
    _assert_security_headers(client.get("/_shell"))
    _assert_security_headers(client.get("/settings"))


def test_htmx_partials_carry_security_headers(client: TestClient) -> None:
    response = client.get("/all", headers={"HX-Request": "true"})
    assert response.status_code == 200
    _assert_security_headers(response)


def test_json_errors_and_404_carry_security_headers(client: TestClient) -> None:
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    _assert_security_headers(response)
    _assert_security_headers(client.get("/healthz"))


def test_static_files_carry_security_headers(client: TestClient) -> None:
    response = client.get("/static/js/app.js")
    assert response.status_code == 200
    _assert_security_headers(response)


def test_redirects_and_blocked_posts_carry_security_headers(client: TestClient) -> None:
    redirect = client.post("/prefs", data={"theme": "dark"}, follow_redirects=False)
    assert redirect.status_code == 303
    _assert_security_headers(redirect)
    blocked = client.post("/prefs", data={"theme": "dark"},
                          headers={"Origin": "https://evil.example.local"})
    assert blocked.status_code == 403
    _assert_security_headers(blocked)


def test_headers_already_set_by_a_route_are_kept() -> None:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/framed")
    def framed():
        return PlainTextResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN",
                                                "Referrer-Policy": "no-referrer"})

    response = TestClient(app).get("/framed")
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers.get_list("referrer-policy") == ["no-referrer"]
    assert response.headers["content-security-policy"] == CSP


def test_unhandled_exception_returns_generic_500_with_security_headers() -> None:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_exception_handler(Exception, server_error_handler)

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret internal detail")

    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert "secret" not in response.text
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "no-store"
    _assert_security_headers(response)


def test_real_app_registers_the_500_handler(client: TestClient) -> None:
    assert Exception in client.app.exception_handlers


def test_pages_are_not_cached_but_static_and_posters_keep_their_policy(
    client: TestClient, monkeypatch
) -> None:
    assert client.get("/all").headers["cache-control"] == "no-store"
    assert client.get("/does-not-exist").headers["cache-control"] == "no-store"
    assert client.get("/static/js/app.js").headers["cache-control"] == "public, max-age=604800"

    async def fake_get(ref: str) -> tuple[bytes, str]:
        return b"png", "image/png"

    monkeypatch.setattr(client.app.state.posters, "get", fake_get)
    poster = client.get("/poster", params={"r": "plex:/library/metadata/1/thumb/2"})
    assert poster.headers["cache-control"] == "public, max-age=86400"


def test_existing_cache_control_is_not_overridden() -> None:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/x")
    def x():
        return PlainTextResponse("ok", headers={"Cache-Control": "max-age=5"})

    assert TestClient(app).get("/x").headers.get_list("cache-control") == ["max-age=5"]


def test_scripts_are_versioned(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert re.search(r'src="/static/js/htmx\.min\.js\?v=[^"]+"', body)
    assert re.search(r'src="/static/js/app\.js\?v=[^"]+"', body)
    system = client.get("/_shell").text
    assert "theme.js?v=" in system or "theme.js" not in system


def test_static_assets_are_cached_for_a_week(client: TestClient) -> None:
    for path in ("/static/js/app.js", "/static/js/htmx.min.js", "/static/img/logo.svg",
                 "/static/fonts/Geist-Variable.woff2"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "public, max-age=604800", path


def test_html_caching_is_unchanged(client: TestClient) -> None:
    assert "max-age=604800" not in client.get("/_shell").headers.get("cache-control", "")


def test_no_inline_script_or_style_in_templates() -> None:
    for path in (_WEB / "templates").rglob("*.html"):
        text = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.S)  # Jinja comments
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text), path.name
        assert "<style" not in text, path.name
        assert not re.search(r"\sstyle=", text), path.name
        assert not re.search(r"\son[a-z]+=", text), path.name
        assert "javascript:" not in text, path.name
        assert "hx-on" not in text, path.name


def test_htmx_is_configured_for_a_strict_csp(client: TestClient) -> None:
    body = client.get("/_shell").text
    meta = re.search(r"<meta name=\"htmx-config\" content='([^']*)'>", body)
    assert meta
    assert '"includeIndicatorStyles":false' in meta.group(1)
    assert '"allowEval":false' in meta.group(1)
    assert '"allowScriptTags":false' in meta.group(1)
    assert body.index('name="htmx-config"') < body.index("htmx.min.js")


def test_asset_urls_carry_content_hash_that_changes_with_css(tmp_path, monkeypatch) -> None:
    from divanarr.web import deps

    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "app.css").write_text("a{}")
    monkeypatch.setattr(deps, "_STATIC", tmp_path)
    deps.asset_version.cache_clear()
    first = deps.asset_version()
    (tmp_path / "css" / "app.css").write_text("b{}")
    deps.asset_version.cache_clear()
    second = deps.asset_version()
    deps.asset_version.cache_clear()
    assert first != second
    assert re.fullmatch(r"[0-9a-f]{10}", first)


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_api_docs_are_not_served(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404
