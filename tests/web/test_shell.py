import re
from pathlib import Path

from fastapi.testclient import TestClient

from divanarr import __version__, i18n


def _html_tag(body: str) -> str:
    match = re.search(r"<html[^>]*>", body)
    assert match
    return match.group(0)


def test_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_root_redirects_to_all(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/all"


def test_lang_from_accept_language(client: TestClient) -> None:
    response = client.get("/_shell", headers={"Accept-Language": "it-IT,it;q=0.9,en;q=0.8"})
    assert response.status_code == 200
    assert 'lang="it"' in _html_tag(response.text)
    english = client.get("/_shell", headers={"Accept-Language": "de-DE,en;q=0.5"})
    assert 'lang="en"' in _html_tag(english.text)


def test_lang_cookie_overrides_header(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    response = client.get("/_shell", headers={"Accept-Language": "it-IT"})
    assert 'lang="en"' in _html_tag(response.text)


def test_theme_cookie_sets_data_theme(client: TestClient) -> None:
    assert 'data-theme="system"' in _html_tag(client.get("/_shell").text)
    client.cookies.set("theme", "dark")
    assert 'data-theme="dark"' in _html_tag(client.get("/_shell").text)
    client.cookies.set("theme", "bogus")
    assert 'data-theme="system"' in _html_tag(client.get("/_shell").text)


def test_shell_has_css_nav_and_skip_link(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert '<link rel="stylesheet" href="/static/css/app.css' in body
    assert 'href="#main"' in body
    for path in ("/all", "/history", "/settings"):
        assert f'href="{path}"' in body


def test_prefs_sets_cookies(client: TestClient) -> None:
    response = client.post("/prefs", data={"theme": "dark", "lang": "it"})
    assert response.status_code == 204
    assert response.headers["hx-refresh"] == "true"
    cookies = response.headers.get_list("set-cookie")
    theme = next(c for c in cookies if c.startswith("theme="))
    lang = next(c for c in cookies if c.startswith("lang="))
    for cookie, value in ((theme, "theme=dark"), (lang, "lang=it")):
        assert cookie.startswith(value + ";")
        assert "Max-Age=31536000" in cookie
        assert "SameSite=lax" in cookie or "SameSite=Lax" in cookie
    page = client.get("/_shell")
    assert 'data-theme="dark"' in _html_tag(page.text)
    assert 'lang="it"' in _html_tag(page.text)


def test_prefs_rejects_invalid_values(client: TestClient) -> None:
    response = client.post("/prefs", data={"theme": "neon"})
    assert response.status_code == 400
    assert "set-cookie" not in response.headers


def test_poster_invalid_ref_returns_placeholder_svg(client: TestClient) -> None:
    response = client.get("/poster", params={"r": "foo:bar"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content.startswith(b"<svg")


def test_poster_missing_ref_is_400(client: TestClient) -> None:
    assert client.get("/poster").status_code == 400


def test_status_chip_shows_never_without_runs(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    response = client.get("/status-chip")
    assert response.status_code == 200
    assert 'id="status-chip"' in response.text
    assert i18n.t("en", "status.never") in response.text
    assert 'hx-trigger="every 60s"' in response.text


def test_refresh_returns_202(client: TestClient) -> None:
    assert client.post("/refresh").status_code == 202
    htmx = client.post("/refresh", headers={"HX-Request": "true"})
    assert htmx.status_code == 202
    assert 'id="status-chip"' in htmx.text


def test_source_errors_show_banner(client: TestClient) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    client.app.state.repo.record_run("plex", now, now, False, "plex exploded", 0)
    body = client.get("/_shell").text
    assert "plex exploded" in body
    assert 'role="alert"' in body


def test_missing_it_key_falls_back_to_en(monkeypatch) -> None:
    monkeypatch.setitem(i18n._CATALOGS, "en", {"only.en": "English {n}"})
    monkeypatch.setitem(i18n._CATALOGS, "it", {})
    assert i18n.t("it", "only.en", n=3) == "English 3"
    assert i18n.t("en", "nowhere.key") == "nowhere.key"


def test_locales_have_same_keys() -> None:
    assert set(i18n._CATALOGS["en"]) == set(i18n._CATALOGS["it"])


def test_lang_toggle_is_globe_icon_with_named_target(client: TestClient) -> None:
    client.cookies.set("lang", "it")
    body = client.get("/_shell").text
    header = body[body.index("<header") : body.index("</header>")]
    button = re.search(r'<button[^>]*name="lang"[^>]*>(.*?)</button>', header, re.S)
    assert button
    opening = re.match(r"<button[^>]*>", button.group(0)).group(0)
    assert "btn-icon" in opening
    assert "<svg" in button.group(1)
    assert 'value="en"' in opening
    assert 'lang="en"' in opening
    assert 'aria-label="EN — Switch to English"' in opening
    assert "title=" in opening
    assert re.sub(r"<[^>]+>", "", button.group(1)).strip() == ""


def test_header_has_palette_stripe(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert re.search(r'<div[^>]*class="[^"]*palette-stripe[^"]*"[^>]*aria-hidden="true"', body)


def test_header_has_no_overflow_menu(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert '<details class="menu' not in body
    header = body[body.index("<header") : body.index("</header>")]
    assert "<details" not in header
    for marker in ('name="theme"', 'name="lang"', 'hx-post="/refresh"'):
        assert marker in header


def test_sidebar_footer_illustration(client: TestClient) -> None:
    for lang, text in (("it", "buona visione_"), ("en", "enjoy the show_")):
        client.cookies.set("lang", lang)
        body = client.get("/_shell").text
        nav = re.search(r"<nav[^>]*>.*?</nav>", body, re.S).group(0)
        assert text in nav
        assert '<svg' in nav and 'aria-hidden="true"' in nav
        assert 'viewBox="0 0 64 64"' in nav


def test_wordmark_underscore_hidden(client: TestClient) -> None:
    body = client.get("/_shell").text
    header = body[body.index("<header") : body.index("</header>")]
    assert re.search(r'<span aria-hidden="true"[^>]*>_</span>', header)
    assert "<title>Divanarr</title>" in body


def test_system_theme_follows_live_os_changes(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert 'addEventListener("change"' in body
    assert "prefers-color-scheme: dark" in body
    client.cookies.set("theme", "dark")
    assert 'addEventListener("change"' not in client.get("/_shell").text


def test_meta_description_is_localized(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    en = re.search(r'<meta name="description" content="([^"]+)"', client.get("/_shell").text)
    client.cookies.set("lang", "it")
    it = re.search(r'<meta name="description" content="([^"]+)"', client.get("/_shell").text)
    assert en and it and en.group(1) != it.group(1)


def test_poster_image_is_cached_by_the_browser(client: TestClient, monkeypatch) -> None:
    async def fake_get(ref: str) -> tuple[bytes, str]:
        return b"png-bytes", "image/png"

    monkeypatch.setattr(client.app.state.posters, "get", fake_get)
    response = client.get("/poster", params={"r": "plex:/library/metadata/1/thumb/2"})
    assert response.content == b"png-bytes"
    assert response.headers["cache-control"] == "public, max-age=86400"
    assert response.headers["x-content-type-options"] == "nosniff"


_WEB = Path(__file__).parent.parent.parent / "divanarr" / "web"


def test_font_files_served(client: TestClient) -> None:
    css = (_WEB / "static" / "css" / "input.css").read_text()
    face_urls = re.findall(r"@font-face\s*\{[^}]*?url\(([^)]+)\)", css)
    assert len(face_urls) == 2
    for raw in face_urls:
        path = raw.strip("'\"")
        assert path.startswith("/static/fonts/")
        response = client.get(path)
        assert response.status_code == 200
        assert len(response.content) > 10_000


def test_no_external_asset_urls(client: TestClient) -> None:
    css = (_WEB / "static" / "css" / "input.css").read_text()
    html = client.get("/_shell").text
    pattern = r"fonts\.googleapis|gstatic|(?:src|href)=[\"']https?://|url\([\"']?(?:https?:)?//"
    assert not re.search(pattern, html)
    assert not re.search(pattern, css)
    assert "http://" not in css and "https://" not in css


def test_status_chip_label_is_in_dom_and_sr_only(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    body = client.get("/_shell").text
    chip = re.search(r'<span id="status-chip".*?</span>\s*</span>|<span id="status-chip".*', body, re.S).group(0)
    assert re.search(r'class="sr-only[^"]*"[^>]*>.*never', chip, re.S)


def test_home_link_has_app_title_aria_label(client: TestClient) -> None:
    body = client.get("/_shell").text
    assert re.search(r'<a href="/all"[^>]*aria-label="Divanarr"', body)
