from pathlib import Path

import pytest

from divanarr.db import Repo, connect, migrate
from divanarr.links import ICONS, MAX_LINKS, LinkError, LinksService

URL = "https://app.example.local/"


@pytest.fixture
def links(tmp_path: Path):
    conn = connect(tmp_path / "test.db")
    migrate(conn)
    yield LinksService(Repo(conn))
    conn.close()


def test_add_trims_and_appends_in_order(links: LinksService) -> None:
    links.add(" Sonarr ", URL, "sonarr")
    links.add("Radarr", URL, "radarr")
    listed = links.list()
    assert [link.name for link in listed] == ["Sonarr", "Radarr"]
    assert [link.position for link in listed] == [0, 1]


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "//evil.example.local",
        "ftp://x.example.local",
        "https://",
        "https://" + "a" * 2050,
        "JaVaScRiPt:alert(1)",
        "  javascript:alert(1)",
        "java\tscript:alert(1)",
        "\x00javascript:alert(1)",
        "https://\xa0x.example.local",
        "https://x.example.local/\u200bpath",
        "https://x.example.local:99999/",
    ],
)
def test_rejects_bad_urls(links: LinksService, url: str) -> None:
    with pytest.raises(LinkError):
        links.add("X", url, "link")
    assert links.list() == []


def test_accepts_http_and_https_with_port_and_path(links: LinksService) -> None:
    a = links.add("A", " http://sonarr.example.local:8989/ ", "sonarr")
    b = links.add("B", "https://radarr.example.local/app?x=1", "radarr")
    assert a.url == "http://sonarr.example.local:8989/"
    assert b.url == "https://radarr.example.local/app?x=1"
    assert [link.url for link in links.list()] == [a.url, b.url]


@pytest.mark.parametrize("name", ["", "   ", "x" * 41])
def test_rejects_empty_and_long_names(links: LinksService, name: str) -> None:
    with pytest.raises(LinkError) as caught:
        links.add(name, URL, "link")
    assert caught.value.key
    assert links.list() == []


def test_name_of_40_characters_is_accepted(links: LinksService) -> None:
    assert links.add("x" * 40, URL, "link").name == "x" * 40


def test_unknown_icon_falls_back_to_link(links: LinksService) -> None:
    assert ICONS[0] == "link"
    assert links.add("X", URL, "nope").icon == "link"
    assert links.add("Y", URL, "sonarr").icon == "sonarr"


def test_limit_is_30(links: LinksService) -> None:
    for i in range(30):
        links.add(f"L{i}", URL, "link")
    with pytest.raises(LinkError):
        links.add("L30", URL, "link")
    assert len(links.list()) == 30


def test_update_changes_fields_and_validates(links: LinksService) -> None:
    link = links.add("A", URL, "sonarr")
    updated = links.update(link.id, " B ", "https://b.example.local/", "radarr")
    assert (updated.name, updated.url, updated.icon, updated.position) == (
        "B", "https://b.example.local/", "radarr", 0,
    )
    with pytest.raises(LinkError):
        links.update(link.id, "B", "javascript:alert(1)", "radarr")
    assert links.list() == [updated]


def test_move_swaps_neighbours_and_ignores_edges(links: LinksService) -> None:
    a, b, c = (links.add(n, URL, "link") for n in ("A", "B", "C"))
    links.move(a.id, "up")
    links.move(c.id, "down")
    assert [link.name for link in links.list()] == ["A", "B", "C"]
    links.move(a.id, "down")
    assert [link.name for link in links.list()] == ["B", "A", "C"]
    assert [link.position for link in links.list()] == [0, 1, 2]
    links.move(c.id, "up")
    assert [link.name for link in links.list()] == ["B", "C", "A"]
    assert b.id in {link.id for link in links.list()}


def test_delete_keeps_positions_contiguous(links: LinksService) -> None:
    _, b, _ = (links.add(n, URL, "link") for n in ("A", "B", "C"))
    links.delete(b.id)
    listed = links.list()
    assert [link.name for link in listed] == ["A", "C"]
    assert [link.position for link in listed] == [0, 1]


def test_unknown_id_raises_lookup_error(links: LinksService) -> None:
    with pytest.raises(LookupError):
        links.update(999, "A", URL, "link")
    with pytest.raises(LookupError):
        links.move(999, "up")
    with pytest.raises(LookupError):
        links.delete(999)


def test_rejects_control_characters_spaces_and_missing_slashes(links: LinksService) -> None:
    for url in ("https://a.example.local/\nx", "https://a b.example.local/", "http:/x"):
        with pytest.raises(LinkError):
            links.add("X", url, "link")
    assert links.list() == []


def _raw_insert(links: LinksService, name: str, url: str, icon: str, position: int) -> None:
    with links._repo.transaction():
        links._repo.conn.execute(
            "INSERT INTO links (name, url, icon, position) VALUES (?, ?, ?, ?)",
            (name, url, icon, position),
        )


def test_list_skips_bad_stored_urls_and_maps_unknown_icons(links: LinksService) -> None:
    _raw_insert(links, "Evil", "javascript:alert(1)", "sonarr", 0)
    _raw_insert(links, "Odd", "https://odd.example.local/", "no-such-logo", 1)
    listed = links.list()
    assert [(link.name, link.icon) for link in listed] == [("Odd", "link")]
    # A hidden row still takes part in ordering, so moves and deletes keep working.
    links.move(listed[0].id, "up")
    links.delete(listed[0].id)
    assert links.list() == []


def test_check_stored_refuses_what_add_would(links: LinksService) -> None:
    links.add("Fine", URL, "sonarr")
    links.check_stored()
    for row in (
        ("Evil", "javascript:alert(1)", "link"),
        ("x" * 41, URL, "link"),
        (" padded ", URL, "link"),
        ("Data", "data:text/html,x", "link"),
    ):
        fresh = LinksService(links._repo)
        _raw_insert(fresh, *row, 5)
        with pytest.raises(LinkError):
            fresh.check_stored()
        with fresh._repo.transaction():
            fresh._repo.conn.execute("DELETE FROM links WHERE position = 5")
    for i in range(MAX_LINKS):
        _raw_insert(links, f"L{i}", URL, "link", 10 + i)
    with pytest.raises(LinkError):
        links.check_stored()
