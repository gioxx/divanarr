import io
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from divanarr import db as db_module
from divanarr.links import ICONS

APPS = Path(__file__).resolve().parents[2] / "divanarr" / "web" / "static" / "img" / "apps"
HX = {"HX-Request": "true"}
SONARR = {"name": "Sonarr", "url": "http://sonarr.example.local:8989/", "icon": "sonarr"}


@pytest.fixture
def web(client: TestClient) -> TestClient:
    client.cookies.set("lang", "en")
    client.follow_redirects = False
    return client


def _links(client: TestClient):
    return client.app.state.links.list()


def test_card_lists_links_with_logo_and_new_tab_links(web: TestClient) -> None:
    web.app.state.links.add(**SONARR)
    body = web.get("/settings").text
    assert 'id="links-card"' in body
    assert "Sonarr" in body
    assert 'src="/static/img/apps/sonarr.svg"' in body
    assert 'href="http://sonarr.example.local:8989/"' in body
    assert 'target="_blank"' in body
    assert 'rel="noopener noreferrer"' in body


def test_empty_card_shows_hint(web: TestClient) -> None:
    body = web.get("/settings").text
    assert 'id="links-card"' in body
    assert "No links yet" in body


def test_add_via_post_redirects_and_htmx_returns_card(web: TestClient) -> None:
    response = web.post("/settings/links", data=SONARR)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    response = web.post("/settings/links", data={**SONARR, "name": "Radarr"}, headers=HX)
    assert response.status_code == 200
    assert response.text.lstrip().startswith("<section")
    assert 'id="links-card"' in response.text
    assert "Radarr" in response.text
    assert "<html" not in response.text
    assert [link.name for link in _links(web)] == ["Sonarr", "Radarr"]


def test_bad_url_is_400_and_not_stored(web: TestClient) -> None:
    response = web.post("/settings/links", data={**SONARR, "url": "javascript:alert(1)"})
    assert response.status_code == 400
    assert _links(web) == []
    response = web.post(
        "/settings/links", data={**SONARR, "url": "javascript:alert(1)"}, headers=HX
    )
    assert response.status_code == 400
    assert 'id="links-card"' in response.text
    assert 'role="alert"' in response.text
    # The submitted name comes back in the form; the hostile URL is never an href.
    assert 'value="Sonarr"' in response.text
    assert 'href="javascript' not in response.text
    assert _links(web) == []


def test_edit_move_delete_routes(web: TestClient) -> None:
    a = web.app.state.links.add(**SONARR)
    b = web.app.state.links.add("Radarr", "https://radarr.example.local/", "radarr")

    response = web.post(
        f"/settings/links/{a.id}", data={"name": "Sonarr 4K", "url": SONARR["url"], "icon": "sonarr"}
    )
    assert response.status_code == 303
    assert _links(web)[0].name == "Sonarr 4K"
    response = web.post(f"/settings/links/{a.id}", data={**SONARR, "url": "ftp://x"}, headers=HX)
    assert response.status_code == 400
    assert _links(web)[0].url == SONARR["url"]

    response = web.post(f"/settings/links/{b.id}/move", data={"direction": "up"}, headers=HX)
    assert response.status_code == 200
    assert [link.name for link in _links(web)] == ["Radarr", "Sonarr 4K"]
    assert web.post(f"/settings/links/{b.id}/move", data={"direction": "left"}).status_code == 400
    assert web.post(f"/settings/links/{b.id}/move", data={"direction": "down"}).status_code == 303

    response = web.post(f"/settings/links/{a.id}/delete", headers=HX)
    assert response.status_code == 200
    assert [link.name for link in _links(web)] == ["Radarr"]

    long_id = "9" * 25
    for link_id in ("999", long_id, "abc", "-1", "١"):
        assert web.post(f"/settings/links/{link_id}", data=SONARR).status_code == 404
        move = web.post(f"/settings/links/{link_id}/move", data={"direction": "up"})
        assert move.status_code == 404
        assert web.post(f"/settings/links/{link_id}/delete").status_code == 404
    assert [link.name for link in _links(web)] == ["Radarr"]


def test_cross_site_post_is_403(web: TestClient) -> None:
    response = web.post(
        "/settings/links", data=SONARR, headers={"Origin": "http://evil.example.com"}
    )
    assert response.status_code == 403
    assert _links(web) == []


def test_name_is_escaped(web: TestClient) -> None:
    web.app.state.links.add("<b>x</b>", SONARR["url"], "sonarr")
    body = web.get("/settings").text
    assert "<b>x</b>" not in body
    assert "&lt;b&gt;x&lt;/b&gt;" in body


def test_every_icon_has_a_file() -> None:
    assert ICONS[0] == "link"
    assert len(set(ICONS)) == len(ICONS)
    for key in ICONS[1:]:
        text = (APPS / f"{key}.svg").read_text()
        assert "<script" not in text.lower(), key
        assert "<foreignobject" not in text.lower(), key
        assert not re.search(r"\son[a-z]+\s*=", text, re.I), key
        for ref in re.findall(r"(?:xlink:)?href\s*=\s*[\"']([^\"']*)", text, re.I):
            assert ref.startswith(("#", "data:")), (key, ref[:40])
    assert (APPS / "LICENSE").read_text().lstrip().startswith("Apache License")


def test_icon_select_lists_every_icon(web: TestClient) -> None:
    body = web.get("/settings").text
    for key in ICONS:
        assert f'<option value="{key}"' in body


def _zip(path: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("divanarr.db", path.read_bytes())
    return buffer.getvalue()


def _restore(client: TestClient, payload: bytes):
    return client.post(
        "/settings/restore", files={"file": ("backup.zip", payload, "application/zip")}
    )


def test_v4_backup_restores_into_v5(web: TestClient, tmp_path: Path) -> None:
    web.app.state.links.add(**SONARR)
    v4 = tmp_path / "v4.db"
    conn = sqlite3.connect(v4)
    for version, script in enumerate(db_module._MIGRATIONS[:4], start=1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    conn.close()
    assert _restore(web, _zip(v4)).status_code == 303
    state = web.app.state
    assert state.conn.execute("PRAGMA user_version").fetchone()[0] == db_module.SCHEMA_VERSION
    assert _links(web) == []
    # The service follows the reconnected database.
    web.post("/settings/links", data=SONARR)
    assert [link.name for link in _links(web)] == ["Sonarr"]


def test_v5_backup_round_trips_links(web: TestClient) -> None:
    web.app.state.links.add(**SONARR)
    backup = web.get("/settings/backup").content
    web.app.state.links.add("Radarr", "https://radarr.example.local/", "radarr")
    assert _restore(web, backup).status_code == 303
    assert [link.name for link in _links(web)] == ["Sonarr"]


def test_restore_rejects_a_malformed_links_table(web: TestClient, tmp_path: Path) -> None:
    path = tmp_path / "bad.db"
    conn = db_module.connect(path)
    db_module.migrate(conn)
    conn.executescript("DROP TABLE links; CREATE TABLE links (id INTEGER PRIMARY KEY);")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    web.app.state.links.add(**SONARR)
    assert _restore(web, _zip(path)).status_code == 400
    assert [link.name for link in _links(web)] == ["Sonarr"]


def _v5_with(tmp_path: Path, rows: list[tuple[str, str, str]]) -> bytes:
    path = tmp_path / "crafted-links.db"
    path.unlink(missing_ok=True)
    conn = db_module.connect(path)
    db_module.migrate(conn)
    conn.executemany(
        "INSERT INTO links (name, url, icon, position) VALUES (?, ?, ?, ?)",
        [(*row, i) for i, row in enumerate(rows)],
    )
    conn.commit()
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    return _zip(path)


@pytest.mark.parametrize(
    "rows",
    [
        [("Evil", "javascript:alert(1)", "link")],
        [("Data", "data:text/html,<script>x</script>", "link")],
        [("x" * 41, "https://a.example.local/", "link")],
        [(f"L{i}", "https://a.example.local/", "link") for i in range(31)],
    ],
    ids=["javascript", "data", "long-name", "31-links"],
)
def test_restore_refuses_links_add_would_refuse(web: TestClient, tmp_path: Path, rows) -> None:
    web.app.state.links.add(**SONARR)
    response = _restore(web, _v5_with(tmp_path, rows))
    assert response.status_code == 400
    assert [(link.name, link.url) for link in _links(web)] == [("Sonarr", SONARR["url"])]
    assert "javascript:" not in web.get("/settings").text


def test_restore_accepts_unknown_icon_as_generic(web: TestClient, tmp_path: Path) -> None:
    payload = _v5_with(tmp_path, [("Odd", "https://odd.example.local/", "future-logo")])
    assert _restore(web, payload).status_code == 303
    assert [(link.name, link.icon) for link in _links(web)] == [("Odd", "link")]


def test_logo_select_has_a_preview(web: TestClient) -> None:
    web.app.state.links.add(**SONARR)
    body = web.get("/settings").text
    edit = re.search(r'<select id="link-\d+-icon".*?</select>', body, re.S).group(0)
    assert "data-link-icon" in edit
    box = body[body.rindex('<div class="select-box">', 0, body.index(edit)):body.index(edit)]
    assert re.search(r'<img data-link-preview-img[^>]*src="/static/img/apps/sonarr.svg"', box)
    assert re.search(r'<span data-link-preview-generic[^>]*hidden', box)
    new = body[:body.index('id="link-new-icon"')]
    new_box = new[new.rindex('<div class="select-box">'):]
    assert re.search(r'<img data-link-preview-img[^>]*hidden', new_box)
    assert "src=" not in re.search(r"<img data-link-preview-img[^>]*>", new_box).group(0)


def test_refused_edit_keeps_stored_values_for_cancel(web: TestClient) -> None:
    link = web.app.state.links.add(**SONARR)
    response = web.post(
        f"/settings/links/{link.id}",
        data={"name": "Renamed", "url": "ftp://x.example.local", "icon": "nope"},
        headers=HX,
    )
    assert response.status_code == 400
    body = response.text
    assert f'id="link-{link.id}-url" name="url" value="ftp://x.example.local"' in body
    assert f'data-stored="{SONARR["url"]}"' in body
    assert 'data-stored="Sonarr"' in body
    assert 'data-stored="sonarr"' in body
    assert "<details class=\"link-edit\" open>" in body


def test_action_controls_have_stable_ids_and_focus_fallbacks(web: TestClient) -> None:
    a = web.app.state.links.add(**SONARR)
    body = web.post("/settings/links", data={**SONARR, "name": "B"}, headers=HX).text
    for suffix in ("up", "down", "edit", "delete"):
        assert f'id="link-{a.id}-{suffix}"' in body
    assert 'id="links-title" class="card-title" tabindex="-1"' in body
    assert f'data-focus-fallback="link-{a.id}-up"' in body
    assert 'data-focus-fallback="link-new-name"' in body


def test_limit_comes_from_max_links(web: TestClient, monkeypatch) -> None:
    from divanarr.web import routes_settings

    monkeypatch.setattr(routes_settings, "MAX_LINKS", 2)
    web.app.state.links.add(**SONARR)
    web.app.state.links.add(**{**SONARR, "name": "B"})
    body = web.get("/settings").text
    assert 'id="link-new-name"' not in body
    assert "You can keep up to 2 links" in body


def test_refused_31st_link_names_the_limit(web: TestClient) -> None:
    from divanarr.links import MAX_LINKS

    for n in range(MAX_LINKS):
        web.app.state.links.add(**{**SONARR, "name": f"L{n}"})
    response = web.post("/settings/links", data={**SONARR, "name": "extra"}, headers=HX)
    assert response.status_code == 400
    assert f"You can keep up to {MAX_LINKS} links" in response.text
    assert "{max}" not in response.text


# The sidebar group and the header menu live outside the card: every HTMX answer of the card
# carries out-of-band copies of both, so they change without a reload.


def _oob(body: str, wrapper_id: str) -> str:
    """The out-of-band element with `wrapper_id`, up to the next one (or the end)."""
    match = re.search(rf'<div id="{wrapper_id}"[^>]*>', body)
    assert match, wrapper_id
    assert 'hx-swap-oob="true"' in match.group(0)
    rest = body[match.end():]
    following = re.search(r'<div id="(side-links|header-links-slot)"', rest)
    return rest[: following.start()] if following else rest


def test_htmx_add_carries_oob_sidebar_and_header_menu(web: TestClient) -> None:
    body = web.post("/settings/links", data=SONARR, headers=HX).text
    assert body.lstrip().startswith("<section")
    side = _oob(body, "side-links")
    assert re.search(r"<h2[^>]*>\s*Links\s*</h2>", side)
    assert 'href="http://sonarr.example.local:8989/"' in side
    assert "user-link" in side
    header = _oob(body, "header-links-slot")
    assert '<details class="header-links' in header
    assert 'href="http://sonarr.example.local:8989/"' in header


def test_htmx_edit_and_move_refresh_the_oob_copies(web: TestClient) -> None:
    a = web.app.state.links.add(**SONARR)
    b = web.app.state.links.add("Radarr", "https://radarr.example.local/", "radarr")
    body = web.post(
        f"/settings/links/{a.id}", data={**SONARR, "name": "Sonarr 4K"}, headers=HX
    ).text
    assert "Sonarr 4K" in _oob(body, "side-links")
    assert "Sonarr 4K" in _oob(body, "header-links-slot")
    body = web.post(f"/settings/links/{b.id}/move", data={"direction": "up"}, headers=HX).text
    side = _oob(body, "side-links")
    assert side.index("Radarr") < side.index("Sonarr 4K")


def test_htmx_delete_of_last_link_empties_the_oob_wrappers(web: TestClient) -> None:
    a = web.app.state.links.add(**SONARR)
    body = web.post(f"/settings/links/{a.id}/delete", headers=HX).text
    for wrapper in ("side-links", "header-links-slot"):
        part = _oob(body, wrapper)
        assert "<a" not in part and "<details" not in part and "<h2" not in part


def test_refused_htmx_add_keeps_the_oob_copies_current(web: TestClient) -> None:
    web.app.state.links.add(**SONARR)
    body = web.post(
        "/settings/links", data={**SONARR, "name": "Bad", "url": "ftp://x"}, headers=HX
    ).text
    assert 'href="http://sonarr.example.local:8989/"' in _oob(body, "side-links")
    assert 'href="http://sonarr.example.local:8989/"' in _oob(body, "header-links-slot")


def test_plain_posts_and_pages_have_no_oob_markup(web: TestClient) -> None:
    web.app.state.links.add(**SONARR)
    assert web.post("/settings/links", data={**SONARR, "name": "B"}).status_code == 303
    page = web.get("/settings").text
    assert "hx-swap-oob" not in page
    assert 'id="side-links"' in page and 'id="header-links-slot"' in page


@pytest.mark.parametrize("action", ["edit", "move", "delete"])
def test_stale_htmx_action_rerenders_the_card_with_a_notice(web: TestClient, action) -> None:
    a = web.app.state.links.add(**SONARR)
    b = web.app.state.links.add("Radarr", "https://radarr.example.local/", "radarr")
    web.app.state.links.delete(a.id)  # gone in another tab
    path, data = {
        "edit": (f"/settings/links/{a.id}", SONARR),
        "move": (f"/settings/links/{a.id}/move", {"direction": "down"}),
        "delete": (f"/settings/links/{a.id}/delete", {}),
    }[action]
    response = web.post(path, data=data, headers=HX)
    assert response.status_code == 200
    assert response.text.lstrip().startswith("<section")
    assert 'role="status"' in response.text
    assert "That link no longer exists" in response.text
    assert "Radarr" in _oob(response.text, "side-links")
    assert [link.id for link in _links(web)] == [b.id]
    # Without JS it stays a plain 404.
    assert web.post(path, data=data).status_code == 404
