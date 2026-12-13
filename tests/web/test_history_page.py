import re
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from divanarr import i18n
from divanarr.catalog import build_catalog
from divanarr.models import ExternalIds, SourceAccount, WatchFact

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
SHOW = ExternalIds(tvdb=10)


def _account(account_id: str, source: str, username: str) -> SourceAccount:
    return SourceAccount(
        id=account_id, source=source, username=username,
        server_type="plex" if source == "plex" else "jellyfin", direct=source != "tracearr",
    )


def _movie(account: str, title: str, tmdb: int, when: datetime) -> WatchFact:
    return WatchFact(
        account_id=account, kind="movie", title=title, year=1999, ids=ExternalIds(tmdb=tmdb),
        season=None, episode=None, watched_at=when, play_count=1, runtime_minutes=112,
        rating=None, poster=None, show_title=None,
    )


def _episode(account: str, season: int, number: int, when: datetime) -> WatchFact:
    return WatchFact(
        account_id=account, kind="episode", title=f"Pilot {season}x{number}", year=None, ids=SHOW,
        season=season, episode=number, watched_at=when, play_count=1, runtime_minutes=40,
        rating=None, poster=None, show_title="Space Show",
    )


def _rebuild(client: TestClient) -> None:
    state = client.app.state
    state.people.sync_new_accounts()
    state.catalog = build_catalog(state.repo, state.people)


@pytest.fixture
def seeded(client: TestClient) -> TestClient:
    client.cookies.set("lang", "en")
    repo = client.app.state.repo
    repo.upsert_accounts(
        [
            _account("jf-alice", "jellyfin", "alice"),
            _account("plex-alice", "plex", "alice"),
            _account("plex-bob", "plex", "bob"),
            _account("tr-carol", "tracearr", "carol"),
        ],
        seen_at=NOW,
    )
    day = datetime(2026, 12, 12, 23, 30, tzinfo=UTC)
    repo.replace_facts(
        "jf-alice",
        [_movie("jf-alice", "The Matrix", 1, day), _episode("jf-alice", 1, 1, day),
         _episode("jf-alice", 2, 3, day)],
    )
    repo.replace_facts("plex-alice", [_episode("plex-alice", 2, 3, day)])
    repo.replace_facts("plex-bob", [_movie("plex-bob", "Bob Only Film", 9, day)])
    _rebuild(client)
    return client


def _person_id(client: TestClient, name: str) -> int:
    return next(p.id for p in client.app.state.people.list() if p.name == name)


def _show_id(client: TestClient, person_id: int) -> str:
    items = client.app.state.catalog.history(person_id)
    return next(i.title_id for i in items if i.kind == "show")


def test_history_defaults_to_first_household_person(seeded: TestClient) -> None:
    body = seeded.get("/history").text
    assert "The Matrix" in body
    assert "Space Show" in body
    assert "Bob Only Film" not in body
    assert "2 episodes" in body
    alice = _person_id(seeded, "alice")
    assert f"/history/{alice}/show/show%7Ctvdb%3A10" in body
    assert "<select" in body


def test_history_other_person_and_empty(seeded: TestClient) -> None:
    bob = _person_id(seeded, "bob")
    assert "Bob Only Film" in seeded.get("/history", params={"person": bob}).text
    carol = _person_id(seeded, "carol")
    assert "No watch history" in seeded.get("/history", params={"person": carol}).text


def test_history_kind_filter_and_search(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    movies = seeded.get("/history", params={"person": alice, "kind": "movie"}).text
    assert "The Matrix" in movies and "Space Show" not in movies
    shows = seeded.get("/history", params={"person": alice, "kind": "show"}).text
    assert "Space Show" in shows and "The Matrix" not in shows
    found = seeded.get("/history", params={"person": alice, "q": "matr"},
                       headers={"HX-Request": "true"})
    assert "<html" not in found.text
    assert "The Matrix" in found.text and "Space Show" not in found.text
    assert found.headers["vary"] == "HX-Request"


def test_history_no_people(client: TestClient) -> None:
    body = client.get("/history").text
    assert "/settings" in body


def test_show_detail_groups_by_season_with_source_badges(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    response = seeded.get(f"/history/{alice}/show/{_show_id(seeded, alice)}")
    assert response.status_code == 200
    body = response.text
    assert "Space Show" in body and "alice" in body
    assert "Season 1" in body and "Season 2" in body
    assert body.index("Season 1") < body.index("Season 2")
    assert "E03" in body and "Pilot 2x3" in body
    assert "Jellyfin" in body and "Plex" in body
    assert f"/history?person={alice}" in body


def test_show_detail_show_id_is_urlencoded_and_unknown_404(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    bob = _person_id(seeded, "bob")
    assert seeded.get(f"/history/{alice}/show/nope").status_code == 404
    assert seeded.get(f"/history/{bob}/show/{_show_id(seeded, alice)}").status_code == 404


def test_unknown_person_404(seeded: TestClient) -> None:
    assert _show_id(seeded, _person_id(seeded, "alice")) == "show|tvdb:10"
    assert seeded.get("/history/9999/show/show%7Ctvdb%3A10").status_code == 404
    assert seeded.get("/history", params={"person": 9999}).status_code == 404


def test_dates_localized(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    assert "Dec 12, 2026" in seeded.get("/history", params={"person": alice}).text
    seeded.cookies.set("lang", "it")
    body = seeded.get("/history", params={"person": alice}).text
    assert "12 dic 2026" in body
    assert "Stagione 2" in seeded.get(f"/history/{alice}/show/{_show_id(seeded, alice)}").text


def test_format_number_helper() -> None:
    assert i18n.format_number("en", 2340) == "2,340"
    assert i18n.format_number("it", 2340) == "2.340"
    assert i18n.format_number("it", 1234567) == "1.234.567"
    assert i18n.format_number("en", 7) == "7"


def test_format_date_helper() -> None:
    assert i18n.format_date("it", datetime(2026, 12, 12, 23, 59, tzinfo=UTC)) == "12 dic 2026"
    assert i18n.format_date("en", datetime(2026, 3, 1, tzinfo=UTC)) == "Mar 1, 2026"
    assert i18n.format_date("en", None) == "—"


def test_history_without_poster_uses_placeholder(seeded: TestClient) -> None:
    alice = _person_id(seeded, "alice")
    body = seeded.get("/history", params={"person": alice}).text
    assert 'src="/static/img/placeholder.svg"' in body
    show = _show_id(seeded, alice)
    page = seeded.get(f"/history/{alice}/show/{show}").text
    assert 'src="/static/img/placeholder.svg"' in page




def test_history_hides_deleted_movie(seeded: TestClient) -> None:
    from divanarr.library import LibraryItem

    state = seeded.app.state
    state.repo.replace_library("jellyfin", [LibraryItem("movie", ExternalIds(tmdb=1))], NOW)
    state.repo.replace_library("plex", [], NOW)
    state.catalog = build_catalog(state.repo, state.people, library_sources=["jellyfin", "plex"])
    alice = _person_id(seeded, "alice")
    assert "The Matrix" in seeded.get(f"/history?person={alice}").text
    bob = _person_id(seeded, "bob")
    assert "Bob Only Film" not in seeded.get(f"/history?person={bob}").text
    seeded.post("/settings/library", data={"hide_missing": "0"})
    assert "Bob Only Film" in seeded.get(f"/history?person={bob}").text


def test_history_empty_uses_tv(seeded: TestClient) -> None:
    carol = _person_id(seeded, "carol")
    results = seeded.get("/history", params={"person": carol}).text.split('id="results"', 1)[1]
    assert 'data-illustration="tv"' in results


def test_history_person_and_search_one_row(seeded: TestClient) -> None:
    from tests.web.test_all_page import _RowParser

    row = _RowParser(seeded.get("/history").text, "search-row")
    assert row.has("select", id="person")
    assert row.has("input", id="q")


def test_kind_switch_sits_in_search_row_and_is_resent_out_of_band(seeded: TestClient) -> None:
    page = seeded.get("/history").text
    start = page.index('role="search"')
    form = page[start:page.index("</form>", start)]
    assert 'id="history-kinds"' in form
    assert page.count('id="history-kinds"') == 1
    assert 'hx-swap-oob' not in form

    partial = seeded.get("/history?kind=movie", headers={"HX-Request": "true"}).text
    assert re.search(r'id="history-kinds"[^>]*hx-swap-oob="true"', partial)
