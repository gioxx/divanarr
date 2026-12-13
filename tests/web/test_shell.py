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
    response = client.post(
        "/prefs", data={"theme": "dark", "lang": "it"}, headers={"HX-Request": "true"}
    )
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
    # The follower lives in a static file (strict CSP: no inline scripts), loaded
    # synchronously in <head> so it runs before first paint.
    tag = re.compile(r'<script src="/static/js/theme\.js\?v=[^"]+"></script>')
    body = client.get("/_shell").text
    head = body[: body.index("</head>")]
    assert tag.search(head)
    assert head.index("theme.js") < head.index("app.css")
    script = (_WEB / "static" / "js" / "theme.js").read_text()
    assert 'addEventListener("change"' in script
    assert "prefers-color-scheme: dark" in script
    client.cookies.set("theme", "dark")
    assert "theme.js" not in client.get("/_shell").text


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
    # Plain navigation links to the project on GitHub are allowed; assets are not.
    html = re.sub(r'<a href="https://github\.com/gioxx[^"]*"', "<a", html)
    # The user's own quick links (sidebar group and header menu) are navigation, not assets.
    html = re.sub(r'<a href="https?://[^"]*"( target="_blank" rel="noopener noreferrer" class="[^"]*\buser-link\b)', r"<a\1", html)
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


def _prefs_plain(client: TestClient, headers: dict[str, str] | None = None):
    return client.post(
        "/prefs", data={"theme": "light", "lang": "it"}, headers=headers or {},
        follow_redirects=False,
    )


def test_prefs_without_js_redirects_to_same_host_referer_path(client: TestClient) -> None:
    response = _prefs_plain(client, {"Referer": "http://testserver/trakt/titles?q=a&p=2#x"})
    assert response.status_code == 303
    assert response.headers["location"] == "/trakt/titles?q=a&p=2"
    cookies = response.headers.get_list("set-cookie")
    assert any(c.startswith("theme=light;") for c in cookies)
    assert any(c.startswith("lang=it;") for c in cookies)


def test_prefs_without_js_never_redirects_off_host(client: TestClient) -> None:
    for referer in (None, "https://evil.example.local/steal", "http://testserver.evil.local/x",
                    "//evil.example.local/x", "garbage", "http://testserver:99/x"):
        headers = {"Referer": referer} if referer else {}
        response = _prefs_plain(client, headers)
        assert response.status_code == 303, referer
        assert response.headers["location"] == "/all", referer
        assert any(c.startswith("theme=light;") for c in response.headers.get_list("set-cookie"))


def test_prefs_htmx_still_204_with_refresh(client: TestClient) -> None:
    response = client.post("/prefs", data={"theme": "dark"},
                           headers={"HX-Request": "true", "Referer": "http://testserver/all"})
    assert response.status_code == 204
    assert response.headers["hx-refresh"] == "true"
    assert "location" not in response.headers


def test_no_opacity_on_text_component_rules() -> None:
    css = (Path(__file__).parent.parent.parent / "divanarr" / "web" / "static" / "css"
           / "input.css").read_text()
    seg = re.search(r"\.segment-count\s*\{([^}]*)\}", css).group(1)
    assert "opacity-" not in seg
    for selector, body in re.findall(r"([^{}]+)\{([^}]*)\}", css):
        if re.search(r"\btext-(muted|text|accent-text)\b", body):
            assert not re.search(r"(?<![:\w-])opacity-\d", body), selector.strip()


def test_no_h1_is_semibold() -> None:
    templates = Path(__file__).parent.parent.parent / "divanarr" / "web" / "templates"
    for path in templates.rglob("*.html"):
        for tag in re.findall(r"<h1\b[^>]*>", path.read_text()):
            assert "font-semibold" not in tag, f"{path.name}: {tag}"
            assert "tracking-tight" not in tag, f"{path.name}: {tag}"


def test_no_dead_empty_icon_or_tint_accent_or_more_icon() -> None:
    root = Path(__file__).parent.parent.parent / "divanarr" / "web"
    blob = "".join(p.read_text() for p in list(root.rglob("*.html")) + [root / "static/css/input.css"])
    assert "empty-icon" not in blob
    assert "tint-accent" not in blob
    assert 'name == "more"' not in blob


def test_status_chip_matches_icon_buttons_from_sm() -> None:
    css = (Path(__file__).resolve().parents[2] / "divanarr" / "web" / "static" / "css" / "input.css").read_text()
    rule = re.search(r"\.chip \{\s*@apply ([^;]+);", css).group(1).split()
    # Same box as .btn-icon from sm up: 40px tall, 1px border, surface background, 6px radius.
    for cls in ("sm:h-10", "sm:border", "sm:border-border", "sm:bg-surface", "rounded-md"):
        assert cls in rule, cls
    assert "sm:bg-surface-2" not in rule


def test_sidebar_footer_shows_repo_and_version_only(client: TestClient) -> None:
    from divanarr import __version__

    body = client.get("/_shell").text
    footer = body[body.index("sidebar-about"):]
    footer = footer[:footer.index("</nav>")]
    assert f"v{__version__}" in footer
    assert 'href="https://github.com/gioxx/divanarr"' in footer
    assert 'rel="noopener noreferrer"' in footer
    assert "AGPL" not in footer and "©" not in footer



def test_header_logo_follows_the_theme_colour(client: TestClient) -> None:
    body = client.get("/all").text
    header = body[body.index("<header"):body.index("</header>")]
    assert 'class="h-8 w-8 shrink-0 text-logo"' in header
    assert 'stroke="currentColor"' in header
    assert "<img" not in header


def test_switches_are_square_cornered_like_the_buttons() -> None:
    from pathlib import Path

    css = (Path(__file__).parents[2] / "divanarr/web/static/css/input.css").read_text()
    switch_css = css[css.index("  .switch {"):css.index("  .user-code {")]
    assert "rounded-full" not in switch_css


# Quick links: sidebar group (md+) and header menu (below md).

_SONARR = ("Sonarr", "http://sonarr.example.local:8989/", "sonarr")
_RADARR = ("Radarr", "https://radarr.example.local/app?x=1", "radarr")


def _side_nav(body: str) -> str:
    return re.search(r"<nav[^>]*md:flex[^>]*>.*?</nav>", body, re.S).group(0)


def _header(body: str) -> str:
    return body[body.index("<header") : body.index("</header>")]


def test_sidebar_links_group_after_nav(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    links = client.app.state.links
    links.add(*_SONARR)
    links.add(*_RADARR)
    nav = _side_nav(client.get("/_shell").text)
    heading = re.search(r"<h2[^>]*>\s*Links\s*</h2>", nav)
    assert heading
    assert nav.rindex('href="/settings"') < heading.start() < nav.index("sidebar-about")
    group = nav[heading.start() : nav.index("sidebar-about")]
    anchors = re.findall(r"<a [^>]*target=\"_blank\"[^>]*>.*?</a>", group, re.S)
    assert len(anchors) == 2
    assert "Sonarr" in anchors[0] and "Radarr" in anchors[1]
    assert f'href="{_SONARR[1]}"' in anchors[0]
    for anchor in anchors:
        assert 'rel="noopener noreferrer"' in anchor
        assert re.search(r'class="sr-only">\s*\(opens in a new tab\)</span>', anchor)
    assert 'src="/static/img/apps/sonarr.svg"' in anchors[0]


def test_sidebar_link_generic_icon_is_inline(client: TestClient) -> None:
    client.app.state.links.add("Router", "http://router.example.local/", "link")
    nav = _side_nav(client.get("/_shell").text)
    group = nav[nav.index("Router") - 2000 : nav.index("sidebar-about")]
    assert "/static/img/apps/link.svg" not in group
    assert "<svg" in group


def test_no_links_no_group_and_no_header_button(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    body = client.get("/_shell").text
    assert not re.search(r"<h2[^>]*>\s*Links\s*</h2>", _side_nav(body))
    assert "header-links-summary" not in body
    assert "<details" not in _header(body)
    # The empty wrappers stay, so the links card can fill them out of band.
    assert re.search(r'<div id="side-links" class="contents">\s*</div>', _side_nav(body))
    assert re.search(r'<div id="header-links-slot" class="contents">\s*</div>', _header(body))


def test_header_menu_below_md(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    links = client.app.state.links
    links.add(*_SONARR)
    links.add(*_RADARR)
    header = _header(client.get("/_shell").text)
    details = re.search(r'<details class="([^"]*)"[^>]*>(.*?)</details>', header, re.S)
    assert details
    assert "header-links" in details.group(1).split()
    assert "md:hidden" in details.group(1).split()
    summary = re.search(r"<summary[^>]*>", details.group(2)).group(0)
    assert 'aria-label="Links"' in summary
    assert "btn-icon" in summary
    anchors = re.findall(r"<a [^>]*>.*?</a>", details.group(2), re.S)
    assert [("Sonarr" in a, "Radarr" in a) for a in anchors] == [(True, False), (False, True)]
    for anchor in anchors:
        assert 'target="_blank"' in anchor and 'rel="noopener noreferrer"' in anchor
        assert "(opens in a new tab)" in anchor
    # Placed before the refresh button.
    assert header.index("header-links") < header.index('hx-post="/refresh"')


def test_link_hrefs_are_only_http(client: TestClient) -> None:
    client.app.state.links.add(*_SONARR)
    body = client.get("/_shell").text
    hrefs = re.findall(r'<a href="([^"]*)"[^>]*target="_blank"', body)
    hrefs += re.findall(r'<a [^>]*target="_blank"[^>]*href="([^"]*)"', body)
    user_hrefs = [h for h in hrefs if "example.local" in h]
    assert len(user_hrefs) == 2  # sidebar and header menu
    for href in hrefs:
        assert href.startswith(("http://", "https://")), href


def test_user_links_do_not_count_as_external_assets(client: TestClient) -> None:
    client.app.state.links.add(*_SONARR)
    html = client.get("/_shell").text
    assert re.search(r'href="http://sonarr\.example\.local', html)
    test_no_external_asset_urls(client)


def test_switch_thumb_is_centred_in_its_track() -> None:
    from pathlib import Path

    css = (Path(__file__).parents[2] / "divanarr/web/static/css/input.css").read_text()
    switch_css = css[css.index("  .switch {"):css.index("  .user-code {")]
    # Track 72x44 (same height as the card action buttons) with a 1px border leaves 70x42
    # inside; a 36px thumb at 3px gives 3px gaps and travels 28px.
    assert "h-11 w-[72px]" in switch_css and "border border-border" in switch_css
    assert "left-[3px] top-[3px] h-9 w-9" in switch_css
    assert "translateX(28px)" in switch_css
