import re
from pathlib import Path
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens

NOW = datetime.now(UTC)
TOKENS = Tokens("access-secret-123", "refresh-secret-456", NOW + timedelta(days=30))
HX = {"HX-Request": "true"}


def _fact(kind, title, ids, when, show=None, season=None, episode=None, account="jf-alice"):
    return WatchFact(
        account_id=account, kind=kind, title=title, year=None, ids=ids, season=season,
        episode=episode, watched_at=when, play_count=1, runtime_minutes=None, rating=None,
        poster=None, show_title=show,
    )


def _seed(client: TestClient, extra: list[WatchFact] | None = None) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    old = NOW - timedelta(days=100)
    state.repo.replace_facts(
        "jf-alice",
        [
            _fact("movie", "The Matrix", ExternalIds(tmdb=603), NOW - timedelta(hours=3)),
            _fact("movie", "Amélie", ExternalIds(tmdb=194), old),
            _fact("movie", "Zodiac", ExternalIds(tmdb=1949), old),
            _fact("movie", "1917", ExternalIds(tmdb=5), old),
            _fact("episode", "Pilot", ExternalIds(tvdb=5), NOW - timedelta(days=2),
                  show="Some Show", season=1, episode=1),
            _fact("episode", "Pilot", ExternalIds(tvdb=6), old,
                  show="Old Show", season=1, episode=1),
            *(extra or []),
        ],
    )
    state.people.sync_new_accounts()


def _account(client: TestClient, name: str) -> int:
    return client.app.state.trakt_store.add_account(name, TOKENS, baseline_at=NOW)


def _titles(body: str) -> list[str]:
    return re.findall(r'<h2 class="[^"]*" data-row-title>([^<]*)</h2>', body)


def test_titles_filters_type_unassigned_new_account_letter_search(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol, dave = _account(tclient, "carol"), _account(tclient, "dave")
    store.set_rule(carol, "show", frozenset({"show|tvdb:5"}), True)
    store.set_rule(carol, "movie", frozenset({"movie|tmdb:1949"}), False)
    store.set_rule(dave, "movie", frozenset({"movie|tmdb:1949"}), False)

    def names(query: str = "") -> set[str]:
        resp = tclient.get("/trakt/titles" + query)
        assert resp.status_code == 200
        return set(_titles(resp.text))

    everything = {"The Matrix", "Amélie", "Zodiac", "1917", "Some Show", "Old Show"}
    assert names() == everything
    assert names("?type=movie") == {"The Matrix", "Amélie", "Zodiac", "1917"}
    assert names("?type=show") == {"Some Show", "Old Show"}
    assert names("?filter=unassigned") == {"Old Show", "Zodiac"}
    assert names("?filter=new") == {"The Matrix"}
    assert names(f"?account={carol}") == {"The Matrix", "Amélie", "1917", "Some Show"}
    assert names(f"?account={dave}") == {"The Matrix", "Amélie", "1917"}
    assert names("?letter=A") == {"Amélie"}
    assert names("?letter=%23") == {"1917"}
    assert names("?q=amelie") == {"Amélie"}
    assert names("?q=zod&type=movie&filter=unassigned") == {"Zodiac"}
    assert names("?type=bogus&filter=bogus&account=&letter=%2A") == everything
    # a disabled account no longer counts as assigning a title
    store.set_enabled(carol, False)
    assert names("?filter=unassigned") == {"Old Show", "Zodiac", "Some Show"}


def test_titles_unconfigured_is_404(client: TestClient) -> None:
    assert client.get("/trakt/titles").status_code == 404
    assert client.post("/trakt/rules", data={}).status_code == 404


def _more(body: str) -> str:
    import html
    return html.unescape(re.search(r'hx-get="(/trakt/titles\?[^"]+)"', body).group(1))


def test_titles_pages_with_load_more(tclient: TestClient) -> None:
    many = [
        _fact("movie", f"Film {n:03d}", ExternalIds(tmdb=1000 + n), NOW - timedelta(days=60))
        for n in range(120)
    ]
    _seed(tclient, many)
    page1 = tclient.get("/trakt/titles").text
    assert len(_titles(page1)) == 50
    more = _more(page1)
    assert more.startswith("/trakt/titles?after=") and "page=" not in more
    part = tclient.get(more, headers=HX)
    assert "<html" not in part.text and len(_titles(part.text)) == 50
    assert part.headers["vary"] == "HX-Request"
    last = tclient.get(_more(part.text), headers=HX).text
    assert len(_titles(last)) == 26 and "Load more" not in last
    # the filters survive in the next link
    filtered = _more(tclient.get("/trakt/titles?type=movie&q=film").text)
    assert filtered.startswith("/trakt/titles?type=movie&q=film&after=")
    # past the end: no rows, but never the "no match" message while titles exist
    end = tclient.get("/trakt/titles?after=zzzz%1Fmovie%1Fx").text
    assert _titles(end) == [] and "No titles match" not in end
    assert "No titles match" in tclient.get("/trakt/titles?q=nothing-like-this").text


def test_load_more_skips_nothing_when_a_row_leaves_the_filtered_view(tclient: TestClient) -> None:
    shows = [
        _fact("episode", "Pilot", ExternalIds(tvdb=500 + n), NOW - timedelta(days=60),
              show=f"Show {n:03d}", season=1, episode=1)
        for n in range(55)
    ]
    _seed(tclient, shows)
    carol = _account(tclient, "carol")
    first = tclient.get("/trakt/titles?filter=unassigned&type=show&q=Show+0").text
    names = _titles(first)
    assert len(names) == 50 and names[0] == "Show 000"
    more = _more(first)
    # tap the first row's chip: it now sends, so it leaves the "unassigned" view
    tclient.post("/trakt/rules", data={"account_id": carol, "kind": "show",
                                       "title_id": "show|tvdb:500", "state": "send"}, headers=HX)
    rest = _titles(tclient.get(more, headers=HX).text)
    assert rest == [f"Show {n:03d}" for n in range(50, 55)]


def test_titles_ignores_odd_digits_in_numeric_params(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    assert tclient.get("/trakt/titles?account=%C2%B2").status_code == 200  # superscript two
    assert tclient.get("/trakt/titles?account=%D9%A3").status_code == 200  # arabic three


def _pressed(html: str) -> list[str]:
    """The values of the pressed segments, in document order."""
    out = []
    for tag in re.findall(r'<button type="submit" name="state"[^>]*>', html):
        if 'aria-pressed="true"' in tag:
            out.append(re.search(r'value="(\w+)"', tag).group(1))
    return out


def test_rule_control_sets_explicit_state_and_swaps_row(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    _account(tclient, "dave")
    form = {"account_id": str(carol), "kind": "movie", "title_id": "movie|tmdb:603"}

    def post(state: str) -> str:
        resp = tclient.post("/trakt/rules", data={**form, "state": state}, headers=HX)
        assert resp.status_code == 200
        assert "<html" not in resp.text and resp.text.count("<li") == 1  # only that row
        assert resp.text.count("The Matrix") >= 1
        return resp.text

    key = ("movie", "movie|tmdb:603")
    sent = post("send")
    assert store.rules(carol) == {key: True}
    assert _pressed(sent) == ["send", "send"]  # carol sends, dave follows his movie default
    post("send")  # no cycling
    assert store.rules(carol) == {key: True}
    blocked = post("block")
    assert store.rules(carol) == {key: False}
    assert _pressed(blocked) == ["block", "send"]
    cleared = post("default")  # the route still clears a rule, though the UI no longer offers it
    assert store.rules(carol) == {}
    assert _pressed(cleared) == ["send", "send"]


def test_rule_control_markup(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    _account(tclient, "dave")
    page = tclient.get("/trakt/titles?q=matrix").text
    for name in ("carol", "dave"):
        assert re.search(rf'role="group" aria-label="[^"]*{name}[^"]*"', page)
    buttons = re.findall(r'<button type="submit" name="state" value="(\w+)"', page)
    assert buttons == ["send", "block"] * 2  # no "default" segment anymore
    assert _pressed(page) == ["send", "send"]  # one per account: the movie default
    assert "Default:" not in page and 'value="default"' not in page
    tclient.post("/trakt/rules", data={"account_id": carol, "kind": "movie",
                                       "title_id": "movie|tmdb:603", "state": "block"}, headers=HX)
    page = tclient.get("/trakt/titles?q=matrix").text
    assert _pressed(page) == ["block", "send"]
    assert "Activate to change the rule" not in page


def test_rule_missing_or_invalid_state_is_400(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    form = {"account_id": str(carol), "kind": "movie", "title_id": "movie|tmdb:603"}
    for data in (form, {**form, "state": "bogus"}):
        assert tclient.post("/trakt/rules", data=data).status_code == 400
        assert tclient.post("/trakt/rules", data=data, headers=HX).status_code == 400
    assert tclient.app.state.trakt_store.rules(carol) == {}


def test_rule_plain_form_redirects_back(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    form = {"account_id": str(carol), "kind": "movie", "title_id": "movie|tmdb:603",
            "next": "/trakt/titles?q=matrix", "state": "block"}
    resp = tclient.post("/trakt/rules", data=form)
    assert resp.status_code == 303 and resp.headers["location"] == "/trakt/titles?q=matrix"
    assert tclient.app.state.trakt_store.rules(carol) == {("movie", "movie|tmdb:603"): False}
    form["next"] = "https://evil.example/"
    assert tclient.post("/trakt/rules", data=form).headers["location"] == "/trakt/titles"


def test_rule_row_long_names_do_not_overflow(tclient: TestClient) -> None:
    long_title = "T" * 80
    long_user = "u" * 20
    _seed(tclient, [_fact("movie", long_title, ExternalIds(tmdb=777), NOW)])
    _account(tclient, long_user)
    page = tclient.get("/trakt/titles?q=" + "T" * 10).text
    assert long_title in page
    row = page[page.index('<li id="row-'):]
    assert re.search(r'<div class="min-w-0">\s*<h2', row)
    assert re.search(r'class="[^"]*\btruncate\b[^"]*">' + long_user, row)


def test_titles_filters_inline_desktop_and_summary_badge(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    page = tclient.get("/trakt/titles").text
    form = page[page.index('class="search-row'):]
    form = form[: form.index("</form>")]
    assert 'name="q"' in form and '<details class="disclosure filters' in form
    assert 'class="filter-badge"' not in page
    # no JS: the summary must stay reachable from md up (only app.js hides it)
    summary = re.search(r'<summary class="([^"]*)"', page).group(1)
    assert "hidden" not in summary.split()
    assert not any(c.endswith(":hidden") for c in summary.split())
    css = (Path(__file__).parents[2] / "divanarr/web/static/css/input.css").read_text()
    toggle = css[css.index(".filter-toggle {"):].split("}")[0]
    assert "hidden" not in toggle
    active = tclient.get("/trakt/titles?type=movie&filter=unassigned").text
    assert re.search(r'class="filter-badge">2<', active)


def test_rule_rejects_unknown_account_kind_or_title(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    base = {"account_id": str(carol), "kind": "movie", "title_id": "movie|tmdb:603", "state": "send"}
    assert tclient.post("/trakt/rules", data={**base, "account_id": "999"}).status_code == 404
    assert tclient.post("/trakt/rules", data={**base, "title_id": "movie|tmdb:1"}).status_code == 404
    assert tclient.post("/trakt/rules", data={**base, "kind": "show"}).status_code == 404
    assert tclient.post("/trakt/rules", data={**base, "kind": "bogus"}).status_code == 404
    assert tclient.app.state.trakt_store.rules(carol) == {}


def test_rule_written_for_all_tokens_of_title(tclient: TestClient) -> None:
    state = tclient.app.state
    state.repo.upsert_accounts(
        [
            SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True),
            SourceAccount("plex-alice", "plex", "alice", "plex", True),
        ],
        seen_at=NOW,
    )
    state.repo.replace_facts(
        "jf-alice", [_fact("movie", "The Matrix", ExternalIds(tmdb=603), NOW)]
    )
    state.repo.replace_facts(
        "plex-alice",
        [_fact("movie", "The Matrix", ExternalIds(tmdb=603, imdb="tt0133093"), NOW,
               account="plex-alice")],
    )
    state.people.sync_new_accounts()
    carol = _account(tclient, "carol")
    page = tclient.get("/trakt/titles").text
    assert _titles(page) == ["The Matrix"]  # one row for the merged title
    title_id = re.search(r'name="title_id" value="([^"]+)"', page).group(1)
    tclient.post("/trakt/rules", data={"account_id": carol, "kind": "movie",
                                       "title_id": title_id, "state": "send"}, headers=HX)
    both = {("movie", "movie|tmdb:603"): True, ("movie", "movie|imdb:tt0133093"): True}
    assert state.trakt_store.rules(carol) == both
    # conflicting tokens read as block (block wins), and choosing default clears every token
    state.trakt_store.set_rule(carol, "movie", frozenset({"movie|imdb:tt0133093"}), False)
    assert _pressed(tclient.get("/trakt/titles").text) == ["block"]
    tclient.post("/trakt/rules", data={"account_id": carol, "kind": "movie",
                                       "title_id": title_id, "state": "default"}, headers=HX)
    assert state.trakt_store.rules(carol) == {}


def test_titles_page_no_horizontal_overflow_markers(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    body = tclient.get("/trakt/titles").text
    assert "grid-cols-1" in body
    assert re.search(r'<li[^>]*class="[^"]*\bmin-w-0\b', body)
    assert "min-w-0" in body.split("<ul")[1]
    for field in ('name="q"', 'name="type"', 'name="filter"', 'name="account"', 'name="letter"'):
        assert field in body
    assert "<details" in body  # filters sit in a disclosure on mobile


def test_titles_page_without_accounts_explains(tclient: TestClient) -> None:
    _seed(tclient)
    body = tclient.get("/trakt/titles").text
    assert "Connect a Trakt account" in body


def _library(client: TestClient) -> None:
    from divanarr.catalog import build_catalog
    from divanarr.library import LibraryItem

    state = client.app.state
    state.repo.replace_library(
        "jellyfin",
        [LibraryItem("movie", ExternalIds(tmdb=603)),
         LibraryItem("episode", ExternalIds(tvdb=5), season=1, episode=1)],
        NOW,
    )
    state.catalog = build_catalog(state.repo, state.people, library_sources=["jellyfin"])
    assert state.catalog.library is not None


def test_titles_list_hides_titles_not_in_library(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    _library(tclient)
    resp = tclient.get("/trakt/titles")
    assert set(_titles(resp.text)) == {"The Matrix", "Some Show"}
    assert set(_titles(tclient.get("/trakt/titles?type=movie").text)) == {"The Matrix"}
    tclient.post("/settings/library", data={"hide_missing": "0"})
    resp = tclient.get("/trakt/titles")
    assert len(_titles(resp.text)) == 6


def test_titles_paging_and_total_follow_library(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    _library(tclient)
    body = tclient.get("/trakt/titles").text
    assert "2 titles" in body
    assert "Zodiac" not in body


def test_rule_on_hidden_title_still_resolves(tclient: TestClient) -> None:
    from divanarr.web.routes_trakt import _titles as listed

    _seed(tclient)
    carol = _account(tclient, "carol")
    _library(tclient)
    assert "Zodiac" not in tclient.get("/trakt/titles").text
    zodiac = next(t for t in listed(_request(tclient)) if t.title == "Zodiac")
    resp = tclient.post(
        "/trakt/rules",
        data={"account_id": carol, "kind": "movie", "title_id": zodiac.title_id, "state": "send"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    rules = tclient.app.state.trakt_store.rules(carol)
    assert {k for k in rules if k[0] == "movie"} == {("movie", t) for t in zodiac.tokens}
    assert all(rules[("movie", t)] is True for t in zodiac.tokens)


def _request(client: TestClient):
    from types import SimpleNamespace

    return SimpleNamespace(app=client.app)


def test_receives_count_ignores_switch(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    _library(tclient)
    on = tclient.get(f"/trakt/{carol}").text
    tclient.post("/settings/library", data={"hide_missing": "0"})
    off = tclient.get(f"/trakt/{carol}").text
    assert on == off
    # 4 movies are received by default, 3 of them missing from the library
    assert "4 titles" in on  # the 4 movies; the shows default to block


def test_rule_row_without_a_rule_shows_the_account_default(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    page = tclient.get("/trakt/titles?q=some").text
    assert "Some Show" in page
    assert _pressed(page) == ["block"]  # shows default to Block
    store.set_default(carol, "show", True, [])  # nothing known to pin here
    assert _pressed(tclient.get("/trakt/titles?q=some").text) == ["send"]
    assert store.rules(carol) == {}  # the row only shows the default, it stores nothing


def test_tapping_block_on_a_defaulted_send_title_stores_an_explicit_block(
    tclient: TestClient,
) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    assert store.rules(carol) == {}
    resp = tclient.post("/trakt/rules", data={"account_id": carol, "kind": "movie",
                                              "title_id": "movie|tmdb:603", "state": "block"},
                        headers=HX)
    assert resp.status_code == 200
    assert store.rules(carol) == {("movie", "movie|tmdb:603"): False}
    assert _pressed(resp.text) == ["block"]


def test_search_icon_offset_matches_other_search_boxes(tclient: TestClient) -> None:
    page = tclient.get("/trakt/titles").text
    assert "left-3.5" not in page
    assert "absolute left-3 top-1/2" in page
