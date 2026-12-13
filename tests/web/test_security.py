import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from divanarr.web.security import SECURITY_HEADERS, SecurityHeadersMiddleware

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
