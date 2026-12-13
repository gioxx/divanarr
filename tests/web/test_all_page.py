from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from divanarr import i18n
from divanarr.catalog import build_catalog
from divanarr.models import ExternalIds, SeasonInfo, SourceAccount, WatchFact

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
WATCHED = datetime(2026, 1, 5, 20, 0, tzinfo=UTC)
SHOW = ExternalIds(tvdb=10)


def _account(account_id: str, source: str, username: str) -> SourceAccount:
    return SourceAccount(
        id=account_id,
        source=source,
        username=username,
        server_type="plex" if source == "plex" else "jellyfin",
        direct=source != "tracearr",
    )


def _movie(account: str, title: str, tmdb: int, poster: str | None = None) -> WatchFact:
    return WatchFact(
        account_id=account, kind="movie", title=title, year=1999, ids=ExternalIds(tmdb=tmdb),
        season=None, episode=None, watched_at=WATCHED, play_count=1, runtime_minutes=112,
        rating=8.19, poster=poster, show_title=None,
    )


def _episode(account: str, number: int) -> WatchFact:
    return WatchFact(
        account_id=account, kind="episode", title=f"Ep {number}", year=None, ids=SHOW, season=2,
        episode=number, watched_at=WATCHED, play_count=1, runtime_minutes=40, rating=None,
        poster=None, show_title="Space Show",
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
            _account("plex-bob", "plex", "bob"),
            _account("tr-carol", "tracearr", "carol"),
        ],
        seen_at=NOW,
    )
    for account in ("jf-alice", "plex-bob"):
        repo.replace_facts(
            account,
            [
                _movie(account, "The Matrix", 1, poster="jellyfin:item-1:Primary"),
                _movie(account, "Amélie", 2),
            ]
            + [_episode(account, n) for n in range(1, 9)],
        )
    repo.replace_seasons(
        "jellyfin",
        [SeasonInfo(show_ids=SHOW, show_title="Space Show", season=2, episode_count=8,
                    source="jellyfin", poster=None)],
    )
    _rebuild(client)
    return client


def _alien_only_for_alice(client: TestClient) -> None:
    repo = client.app.state.repo
    facts = [f for f in repo.all_facts() if f.account_id == "jf-alice"]
    repo.replace_facts("jf-alice", [*facts, _movie("jf-alice", "Alien", 3)])
    _rebuild(client)


def test_movies_tab_lists_common_movie(seeded: TestClient) -> None:
    _alien_only_for_alice(seeded)
    body = seeded.get("/all").text
    assert "The Matrix" in body
    assert "1999" in body
    assert "1\u00a0h\u00a052\u00a0m" in body
    assert "8.2" in body
    assert "Alien" not in body


def test_seasons_tab_lists_complete_season(seeded: TestClient) -> None:
    body = seeded.get("/all", params={"tab": "seasons"}).text
    assert "Space Show" in body
    assert "S02 · 8\u00a0ep · 5\u00a0h\u00a020\u00a0m" in body
    assert 'aria-current="page"' in body


def test_search_filters_partial_htmx(seeded: TestClient) -> None:
    _alien_only_for_alice(seeded)
    seeded.app.state.people.set_monitored([p.id for p in seeded.app.state.people.list()][:1])
    response = seeded.get("/all", params={"q": "matr"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "Matrix" in response.text
    assert "Alien" not in response.text
    assert "Amélie" not in response.text


def test_history_restore_returns_full_page(seeded: TestClient) -> None:
    response = seeded.get(
        "/all", headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
    )
    assert "<html" in response.text


def test_accent_insensitive_search(seeded: TestClient) -> None:
    body = seeded.get("/all", params={"q": "amelie"}).text
    assert "Amélie" in body
    assert "The Matrix" not in body


def test_no_results_message(seeded: TestClient) -> None:
    body = seeded.get("/all", params={"q": "zzz"}).text
    assert i18n.t("en", "all.empty.no_match", q="zzz") in body.split('id="results"', 1)[1]


def test_set_people_persists_selection(seeded: TestClient) -> None:
    people = seeded.app.state.people
    ids = {p.name: p.id for p in people.list()}
    response = seeded.post(
        "/all/people", data={"person_id": [ids["alice"], ids["carol"]]}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/all"
    assert sorted(people.monitored()) == sorted([ids["alice"], ids["carol"]])
    htmx = seeded.post(
        "/all/people", data={"person_id": [ids["bob"]]}, headers={"HX-Request": "true"}
    )
    assert htmx.status_code == 204
    assert htmx.headers["hx-refresh"] == "true"
    assert people.monitored() == [ids["bob"]]


def test_people_sheet_groups_household_then_friends(seeded: TestClient) -> None:
    body = seeded.get("/all").text
    assert "<dialog" in body
    assert body.index("alice") < body.index("Friends (Tracearr only)") < body.index("carol")
    assert 'name="person_id"' in body


def test_empty_person_message(seeded: TestClient) -> None:
    repo = seeded.app.state.repo
    repo.upsert_accounts([_account("jf-dave", "jellyfin", "dave")], seen_at=NOW)
    _rebuild(seeded)
    body = seeded.get("/all").text
    assert "dave" in body.split('id="results"', 1)[1]


def test_empty_state_without_people_data(client: TestClient) -> None:
    response = client.get("/all")
    assert response.status_code == 200


def test_poster_cards_use_poster_route(seeded: TestClient) -> None:
    body = seeded.get("/all").text
    assert 'src="/poster?r=jellyfin%3Aitem-1%3APrimary"' in body
    assert 'src="/static/img/placeholder.svg"' in body
    assert 'loading="lazy"' in body


def test_nav_marks_all_current(seeded: TestClient) -> None:
    body = seeded.get("/all").text
    assert 'href="/all" class="side-item" aria-current="page"' in body
    assert 'href="/all" class="bottom-item" aria-current="page"' in body


def test_heading_order_has_no_skips(seeded: TestClient) -> None:
    import re

    for params in ({}, {"tab": "seasons"}):
        levels = [int(n) for n in re.findall(r"<h([1-6])[ >]", seeded.get("/all", params=params).text)]
        assert levels[0] == 1 and len(levels) > 1, params
        assert all(b - a <= 1 for a, b in zip(levels, levels[1:])), (params, levels)


def _set_matrix_plays(client: TestClient, plays: dict[str, int]) -> None:
    from dataclasses import replace

    repo = client.app.state.repo
    for account, count in plays.items():
        facts = [
            replace(f, play_count=count) if f.title == "The Matrix" else f
            for f in repo.all_facts()
            if f.account_id == account
        ]
        repo.replace_facts(account, facts)
    _rebuild(client)


def _matrix_card(body: str) -> str:
    start = body.index("The Matrix</h2>")
    return body[start : body.index("</li>", start)]


def test_movie_cards_show_play_count(seeded: TestClient) -> None:
    assert "1 play<" in _matrix_card(seeded.get("/all").text)
    _set_matrix_plays(seeded, {"jf-alice": 3, "plex-bob": 3})
    assert "3 plays<" in _matrix_card(seeded.get("/all").text)
    seeded.cookies.set("lang", "it")
    assert "3 visioni<" in _matrix_card(seeded.get("/all").text)


def test_movie_cards_show_play_range_when_people_differ(seeded: TestClient) -> None:
    _set_matrix_plays(seeded, {"jf-alice": 4, "plex-bob": 2})
    assert "2–4 plays<" in _matrix_card(seeded.get("/all").text)
    seeded.cookies.set("lang", "it")
    assert "2–4 visioni<" in _matrix_card(seeded.get("/all").text)
    _set_matrix_plays(seeded, {"jf-alice": 1, "plex-bob": 1})
    assert "1 visione<" in _matrix_card(seeded.get("/all").text)


def _set_library(client: TestClient, items, sources=("jellyfin", "plex")) -> None:
    from divanarr.library import LibraryItem  # noqa: F401

    state = client.app.state
    for name, source_items in items.items():
        state.repo.replace_library(name, source_items, NOW)
    state.catalog = build_catalog(state.repo, state.people, library_sources=sources)


def _tracearr_movie(client: TestClient) -> None:
    repo = client.app.state.repo
    for account in ("jf-alice", "plex-bob", "tr-carol"):
        facts = [f for f in repo.all_facts() if f.account_id == account]
        repo.replace_facts(account, [*facts, _movie(account, "Gone Film", 7)])
    client.app.state.people.set_monitored(
        [p.id for p in client.app.state.people.list() if p.name in ("alice", "bob", "carol")]
    )


def test_hidden_when_switch_on_and_inventory_complete(seeded: TestClient) -> None:
    from divanarr.library import LibraryItem

    _tracearr_movie(seeded)
    keep = [LibraryItem("movie", ExternalIds(tmdb=1)), LibraryItem("movie", ExternalIds(tmdb=2))]
    _set_library(seeded, {"jellyfin": keep, "plex": []})
    assert "Gone Film" not in seeded.get("/all").text
    response = seeded.post(
        "/settings/library", data={"hide_missing": "0"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "Gone Film" in seeded.get("/all").text


def test_nothing_hidden_when_a_library_source_has_no_inventory(seeded: TestClient) -> None:
    from divanarr.library import LibraryItem

    _tracearr_movie(seeded)
    _set_library(seeded, {"jellyfin": [LibraryItem("movie", ExternalIds(tmdb=1))]})
    assert seeded.app.state.catalog.library is None
    assert "Gone Film" in seeded.get("/all").text


def test_season_stays_while_one_episode_remains_and_deleted_episode_leaves_show_page(
    seeded: TestClient,
) -> None:
    from divanarr.library import LibraryItem

    _set_library(
        seeded,
        {"jellyfin": [LibraryItem("episode", SHOW, season=2, episode=3)], "plex": []},
    )
    assert "Space Show" in seeded.get("/all?tab=seasons").text
    alice = next(p.id for p in seeded.app.state.people.list() if p.name == "alice")
    show_id = next(
        i.title_id for i in seeded.app.state.catalog.history(alice) if i.kind == "show"
    )
    page = seeded.get(f"/history/{alice}/show/{show_id}")
    assert "Ep 3" in page.text
    assert "Ep 4" not in page.text


def _switch_state(body: str) -> str:
    import re

    match = re.search(r'aria-checked="(\w+)"\s+aria-labelledby="hide-missing-label"', body)
    assert match
    return match.group(1)


def test_switch_defaults_on_and_survives_reload(seeded: TestClient) -> None:
    body = seeded.get("/settings").text
    assert 'role="switch"' in body and 'aria-labelledby="hide-missing-label"' in body
    assert _switch_state(body) == "true"
    seeded.post("/settings/library", data={"hide_missing": "0"})
    assert _switch_state(seeded.get("/settings").text) == "false"
    assert seeded.app.state.repo.kv_get("library.hide_missing", True) is False


class _RowParser:
    """Collects the tags found inside the first element with a given class."""

    def __init__(self, html: str, css_class: str) -> None:
        from html.parser import HTMLParser

        found: list[tuple[str, dict[str, str | None]]] = []
        state = {"depth": 0}

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if state["depth"] == 0 and css_class in (a.get("class") or "").split():
                    state["depth"] = 1
                    return
                if state["depth"]:
                    if tag not in {"input", "img", "br", "hr", "meta", "link", "path", "circle"}:
                        state["depth"] += 1
                    found.append((tag, a))

            def handle_startendtag(self, tag, attrs):
                if state["depth"]:
                    found.append((tag, dict(attrs)))

            def handle_endtag(self, tag):
                if state["depth"]:
                    state["depth"] -= 1

        P().feed(html)
        self.tags = found

    def classes(self) -> list[str]:
        return [c for _, a in self.tags for c in (a.get("class") or "").split()]

    def has(self, tag: str, **attrs: str) -> bool:
        return any(
            t == tag and all(a.get(k) == v for k, v in attrs.items()) for t, a in self.tags
        )


def test_all_search_and_tabs_share_one_row(seeded: TestClient) -> None:
    row = _RowParser(seeded.get("/all").text, "search-row")
    assert row.has("input", id="q")
    assert "segmented" in row.classes()


def test_search_htmx_swaps_tabs_out_of_band(seeded: TestClient) -> None:
    body = seeded.get("/all", params={"q": "matr"}, headers={"HX-Request": "true"}).text
    assert 'id="all-tabs"' in body and 'hx-swap-oob="true"' in body
    assert 'id="all-tabs"' in seeded.get("/all").text
    assert 'hx-swap-oob="true"' not in seeded.get("/all").text.split('id="all-tabs"', 1)[1].split(">", 1)[0]


def test_poster_meta_is_mono(seeded: TestClient) -> None:
    card = _matrix_card(seeded.get("/all").text)
    row = card.split("mono-meta", 1)[1]
    assert "justify-between" in row.split(">", 1)[0] or "justify-between" in row
    first_row = row.split("</div>", 1)[0]
    assert "1999" in first_row and "text-rate" in first_row
    assert first_row.index("1999") < first_row.index("text-rate") < first_row.index("8.2")


def test_empty_watched_by_all_uses_sofa(seeded: TestClient) -> None:
    people = seeded.app.state.people
    people.set_monitored([next(p.id for p in people.list() if p.name == "carol")])
    results = seeded.get("/all").text.split('id="results"', 1)[1]
    assert 'data-illustration="sofa"' in results
    people.set_monitored([p.id for p in people.list() if p.name in ("alice", "bob")])
    nomatch = seeded.get("/all", params={"q": "zzz"}).text.split('id="results"', 1)[1]
    assert 'data-illustration="popcorn"' in nomatch


def test_htmx_search_returns_partial_with_oob_tabs(seeded: TestClient) -> None:
    partial = seeded.get("/all", params={"q": "matr"}, headers={"HX-Request": "true"}).text
    assert "<html" not in partial
    assert partial.count('id="all-tabs"') == 1 and 'hx-swap-oob="true"' in partial
    assert "Matrix" in partial
    import re

    counts = re.findall(r'class="segment-count">(\d+)<', partial)
    assert counts == ["1", "0"]
    full = seeded.get("/all", params={"q": "matr"}).text
    assert "<html" in full and full.count('id="all-tabs"') == 1
    assert 'hx-swap-oob' not in full.split('id="all-tabs"', 1)[1].split(">", 1)[0]
