import io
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
        assert "<script" not in text.lower()
        assert " on" not in text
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
    assert state.conn.execute("PRAGMA user_version").fetchone()[0] == 5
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
