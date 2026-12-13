import re
from pathlib import Path
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens

NOW = datetime.now(UTC)
TOKENS = Tokens("access-secret-123", "refresh-secret-456", NOW + timedelta(days=30))
HX = {"HX-Request": "true"}


def _fact(kind, title, ids, when, show=None, season=None, episode=None, account="jf-alice",
          year=None):
    return WatchFact(
        account_id=account, kind=kind, title=title, year=year, ids=ids, season=season,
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
            _fact("movie", "The Matrix", ExternalIds(tmdb=603), NOW - timedelta(hours=3),
                  year=1999),
            _fact("movie", "Amélie", ExternalIds(tmdb=194), old, year=2001),
            _fact("movie", "Zodiac", ExternalIds(tmdb=1949), old, year=2007),
            _fact("movie", "1917", ExternalIds(tmdb=5), old, year=2019),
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


def test_titles_filters_each_alone_and_stacked(tclient: TestClient) -> None:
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
    assert names("?unassigned=1") == {"Old Show", "Zodiac"}
    assert names("?seen_days=7") == {"The Matrix", "Some Show"}
    assert names("?year_from=2000") == {"Amélie", "Zodiac", "1917"}
    assert names("?year_to=1999") == {"The Matrix"}
    assert names("?year_from=2001&year_to=2007") == {"Amélie", "Zodiac"}
    assert names(f"?a{carol}=send") == {"The Matrix", "Amélie", "1917", "Some Show"}
    assert names(f"?a{carol}=block") == {"Zodiac", "Old Show"}
    assert names(f"?a{dave}=send") == {"The Matrix", "Amélie", "1917"}
    assert names("?q=amelie") == {"Amélie"}
    # every filter at once
    assert names(f"?q=e&type=movie&year_from=1990&year_to=2005&seen_days=7&a{carol}=send"
                 f"&a{dave}=send") == {"The Matrix"}
    assert names(f"?type=show&seen_days=365&a{carol}=block&unassigned=1") == {"Old Show"}
    # invalid values are ignored
    assert names("?type=bogus&unassigned=yes&seen_days=5&year_from=abc&year_to=12345"
                 "&a999=send&a1=maybe&sort=nope&dir=up&page=x&letter=A&filter=new") == everything
    # a disabled account no longer counts as assigning a title
    store.set_enabled(carol, False)
    assert names("?unassigned=1") == {"Old Show", "Zodiac", "Some Show"}


def test_account_deep_link_shows_what_the_account_receives(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    account_page = tclient.get(f"/trakt/{carol}").text
    assert f'href="/trakt/titles?a{carol}=send"' in account_page
    legacy = tclient.get(f"/trakt/titles?account={carol}").text
    assert set(_titles(legacy)) == {"The Matrix", "Amélie", "Zodiac", "1917"}
    assert f'id="f-a{carol}"' in legacy and '<option value="send" selected>' in legacy


def test_titles_unconfigured_is_404(client: TestClient) -> None:
    assert client.get("/trakt/titles").status_code == 404
    assert client.post("/trakt/rules", data={}).status_code == 404


def _more(body: str) -> str:
    import html
    return html.unescape(re.search(r'hx-get="(/trakt/titles\?[^"]+)"', body).group(1))


def _cards(body: str) -> str:
    """The phone layout of a full page (both layouts are rendered)."""
    return body[body.index('<ul id="rules"'):] if '<ul id="rules"' in body else body


def _table_titles(body: str) -> list[str]:
    return re.findall(r'<span class="[^"]*" data-row-title>([^<]*)</span>', body)


def test_titles_pages_with_load_more(tclient: TestClient) -> None:
    many = [
        _fact("movie", f"Film {n:03d}", ExternalIds(tmdb=1000 + n), NOW - timedelta(days=60))
        for n in range(120)
    ]
    _seed(tclient, many)
    page1 = tclient.get("/trakt/titles").text
    assert len(_titles(page1)) == 50 and len(_table_titles(page1)) == 50
    more = _more(_cards(page1))
    assert more == "/trakt/titles?page=2&layout=cards"
    assert 'href="/trakt/titles?page=2"' in page1  # the no-JS link has no layout
    part = tclient.get(more, headers=HX)
    assert "<html" not in part.text and len(_titles(part.text)) == 50
    assert part.headers["vary"] == "HX-Request"
    assert "<tr" not in part.text
    last = tclient.get(_more(part.text), headers=HX).text
    assert len(_titles(last)) == 26 and "Load more" not in last
    # page 2 continues page 1 without overlap, in the chosen order
    seen = _titles(page1) + _titles(part.text) + _titles(last)
    assert len(seen) == len(set(seen)) == 126
    assert seen == sorted(seen, key=lambda n: n.casefold().replace("é", "e"))
    desc = tclient.get("/trakt/titles?sort=title&dir=desc").text
    desc2 = tclient.get(_more(_cards(desc)), headers=HX).text
    assert _more(_cards(desc)) == "/trakt/titles?dir=desc&page=2&layout=cards"
    both = _titles(desc) + _titles(desc2)
    assert len(set(both)) == 100 and both == seen[::-1][:100]
    # the table layout gets table rows, with its own "Load more" row
    rows = tclient.get("/trakt/titles?page=2&layout=table", headers=HX).text
    assert rows.lstrip().startswith("<tr") and "<li" not in rows
    assert len(_table_titles(rows)) == 50 and 'hx-target="closest tr"' in rows
    assert "layout=table" in _more(rows)
    # the filters survive in the next link
    filtered = _more(_cards(tclient.get("/trakt/titles?type=movie&q=film").text))
    assert filtered == "/trakt/titles?q=film&type=movie&page=2&layout=cards"
    # past the end: no rows, but never the "no match" message while titles exist
    end = tclient.get("/trakt/titles?page=99").text
    assert _titles(end) == [] and "No titles match" not in end
    assert "No titles match" in tclient.get("/trakt/titles?q=nothing-like-this").text


def test_titles_ignores_odd_digits_in_numeric_params(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    assert tclient.get("/trakt/titles?account=%C2%B2").status_code == 200  # superscript two
    assert tclient.get("/trakt/titles?account=%D9%A3").status_code == 200  # arabic three
    for param in ("year_from", "year_to", "seen_days", "page"):
        assert tclient.get(f"/trakt/titles?{param}=%D9%A3").status_code == 200
    assert tclient.get("/trakt/titles?page=" + "9" * 40).status_code == 200
    huge = "1" * 5000  # past Python's int-from-string digit limit
    for param in ("year_from", "year_to", "seen_days", "page", "account", "a1"):
        assert tclient.get(f"/trakt/titles?{param}={huge}").status_code == 200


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
    page = _cards(tclient.get("/trakt/titles?q=matrix").text)
    for name in ("carol", "dave"):
        assert re.search(rf'role="group" aria-label="[^"]*{name}[^"]*"', page)
    buttons = re.findall(r'<button type="submit" name="state" value="(\w+)"', page)
    assert buttons == ["send", "block"] * 2  # no "default" segment anymore
    assert _pressed(page) == ["send", "send"]  # one per account: the movie default
    assert "Default:" not in page and 'value="default"' not in page
    tclient.post("/trakt/rules", data={"account_id": carol, "kind": "movie",
                                       "title_id": "movie|tmdb:603", "state": "block"}, headers=HX)
    page = _cards(tclient.get("/trakt/titles?q=matrix").text)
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
    active = tclient.get("/trakt/titles?type=movie&unassigned=1").text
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
    assert _pressed(_cards(tclient.get("/trakt/titles").text)) == ["block"]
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
    for field in ('name="q"', 'name="type"', 'name="year_from"', 'name="year_to"',
                  'name="seen_days"', 'name="a1"', 'name="unassigned"', 'name="sort"', 'name="dir"'):
        assert field in body
    assert 'name="filter"' not in body and 'name="letter"' not in body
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
    page = _cards(tclient.get("/trakt/titles?q=some").text)
    assert "Some Show" in page
    assert _pressed(page) == ["block"]  # shows default to Block
    store.set_default(carol, "show", True, [])  # nothing known to pin here
    assert _pressed(_cards(tclient.get("/trakt/titles?q=some").text)) == ["send"]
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


def _unescape(text: str) -> str:
    import html
    return html.unescape(text)


def _chip_links(body: str) -> dict[str, str]:
    """aria-label -> href of each chip's remove link."""
    return {
        _unescape(label): _unescape(href)
        for href, label in re.findall(
            r'<a class="filter-chip" href="([^"]+)"[^>]*aria-label="([^"]+)"', body)
    }


def test_sort_headers_toggle_direction_and_mark_the_active_column(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    page = tclient.get("/trakt/titles?type=movie").text
    heads = re.findall(r'<th scope="col" class="sortable[^"]*"( aria-sort="\w+")?>\s*'
                       r'<a id="sort-(\w+)" class="sort-link" href="([^"]+)"', page)
    by_col = {col: (aria.strip(), _unescape(href)) for aria, col, href in heads}
    assert set(by_col) == {"title", "kind", "year", "seen", f"acc{carol}"}
    assert by_col["title"] == ('aria-sort="ascending"', "/trakt/titles?type=movie&dir=desc")
    assert by_col["year"] == ("", "/trakt/titles?type=movie&sort=year")
    assert by_col[f"acc{carol}"][1] == f"/trakt/titles?type=movie&sort=acc{carol}"
    assert page.count("aria-sort=") == 1
    account_head = page[page.index(f'id="sort-acc{carol}"'):].split("</a>")[0]
    assert '<span class="sr-only">Sort by </span>' in account_head
    assert '<option value="acc%d">carol</option>' % carol in page  # the phone sort select
    # every header link is also an htmx link that swaps the page section and pushes the URL
    link = page[page.index('id="sort-year"'):].split(">")[0]
    assert 'hx-target="#titles-page"' in link and 'hx-push-url="true"' in link
    desc = tclient.get("/trakt/titles?sort=year&dir=desc").text
    assert re.search(r'aria-sort="descending">\s*<a id="sort-year"[^>]*href="/trakt/titles\?sort=year"', desc)
    assert 'rotate-90' in desc[desc.index('id="sort-year"'):desc.index("</th>", desc.index('id="sort-year"'))]


def test_sorting_by_columns_orders_rows(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    store.set_rule(carol, "movie", frozenset({"movie|tmdb:194"}), False)  # Amélie: block

    def order(query: str) -> list[str]:
        return _titles(tclient.get("/trakt/titles?type=movie&" + query).text)

    assert order("") == ["1917", "Amélie", "The Matrix", "Zodiac"]
    assert order("dir=desc") == ["Zodiac", "The Matrix", "Amélie", "1917"]
    assert order("sort=year") == ["The Matrix", "Amélie", "Zodiac", "1917"]
    assert order("sort=year&dir=desc") == ["1917", "Zodiac", "Amélie", "The Matrix"]
    assert order("sort=seen&dir=desc")[0] == "The Matrix"
    assert order(f"sort=acc{carol}") == ["1917", "The Matrix", "Zodiac", "Amélie"]
    assert order(f"sort=acc{carol}&dir=desc") == ["Amélie", "1917", "The Matrix", "Zodiac"]
    assert order("sort=acc999") == order("")  # not an account: title order
    kinds = _titles(tclient.get("/trakt/titles?sort=kind&dir=desc").text)
    assert kinds[:2] == ["Old Show", "Some Show"]


def test_chips_each_remove_one_filter_and_reset_the_page(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    query = (f"q=e&type=movie&year_from=1990&year_to=2020&seen_days=365&a{carol}=send"
             "&unassigned=1&sort=year&dir=desc&page=2")
    page = tclient.get("/trakt/titles?" + query).text
    chips = _chip_links(page)
    rest = "sort=year&dir=desc"
    full = {"q": "e", "type": "movie", "year_from": "1990", "year_to": "2020",
            "seen_days": "365", f"a{carol}": "send", "unassigned": "1"}

    def without(key: str) -> str:
        from urllib.parse import urlencode
        kept = {k: v for k, v in full.items() if k != key}
        return "/trakt/titles?" + urlencode(kept) + "&" + rest

    assert chips == {
        "Remove filter: Search: e": without("q"),
        "Remove filter: Type: Movies": without("type"),
        "Remove filter: From 1990": without("year_from"),
        "Remove filter: Until 2020": without("year_to"),
        "Remove filter: First seen: last 365 days": without("seen_days"),
        "Remove filter: carol: Send": without(f"a{carol}"),
        "Remove filter: Not sent to any account": without("unassigned"),
    }
    assert all("page=" not in url for url in chips.values())
    # "Remove all filters" keeps the sort
    assert re.search(r'<a class="filter-clear" href="/trakt/titles\?sort=year&amp;dir=desc"', page)
    assert 'class="filter-badge">6<' in page  # the search box is not counted
    # with no sort chosen, "Remove all filters" is the bare page
    plain = tclient.get("/trakt/titles?type=show").text
    assert re.search(r'<a class="filter-clear" href="/trakt/titles"', plain)
    assert "filter-chip" not in tclient.get("/trakt/titles").text
    assert "filter-clear" not in tclient.get("/trakt/titles?sort=year").text


def test_chip_labels_in_italian(tclient: TestClient) -> None:
    _seed(tclient)
    tclient.cookies.set("lang", "it")
    page = tclient.get("/trakt/titles?type=movie").text
    assert "Rimuovi filtro: Tipo: Film" in _chip_links(page)
    assert "Rimuovi tutti i filtri" in page


def test_filter_form_applies_on_change_with_a_noscript_fallback(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    page = tclient.get("/trakt/titles").text
    form = page[page.index('<form id="titles-filters"'):]
    form = form[: form.index("</form>")]
    head = form.split(">")[0]
    assert 'method="get"' in head and 'hx-get="/trakt/titles"' in head
    assert "change" in head and 'hx-target="#titles-results"' in head
    # the only submit button is the no-JS one
    assert form.count('type="submit"') == 1
    assert re.search(r'<noscript><button type="submit"[^>]*>Apply</button></noscript>', form)
    assert "Reset" not in page
    # a plain GET of the form's fields (empty ones included) works without JS
    resp = tclient.get("/trakt/titles?q=&type=movie&year_from=&year_to=&seen_days=&a1="
                       "&sort=title&dir=asc")
    assert set(_titles(resp.text)) == {"The Matrix", "Amélie", "Zodiac", "1917"}
    # htmx gets the full page (it selects the results) and the canonical URL to push
    hx = tclient.get("/trakt/titles?q=&type=movie&year_from=&sort=title&dir=asc", headers=HX)
    assert hx.headers["hx-push-url"] == "/trakt/titles?type=movie"
    assert 'id="titles-results"' in hx.text and 'id="filter-badge"' in hx.text
    restore = tclient.get("/trakt/titles", headers={**HX, "HX-History-Restore-Request": "true"})
    assert "hx-push-url" not in restore.headers and "<html" in restore.text


def test_page_has_both_layouts_without_duplicate_ids(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    _account(tclient, "dave")
    page = tclient.get("/trakt/titles").text
    assert re.search(r'<div class="data-table-wrap[^"]*\bhidden md:block', page)
    assert re.search(r'<ul id="rules" class="[^"]*\bmd:hidden', page)
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    assert page.count('<tr id="trow-') == 6 and page.count('<li id="row-') == 6
    # year and first seen leave the table below lg
    assert page.count('class="sortable hidden lg:table-cell"') == 2
    assert "style=" not in page and not re.search(r"\son[a-z]+=", page)


def test_rule_swap_returns_the_layout_it_came_from(tclient: TestClient) -> None:
    _seed(tclient)
    carol = _account(tclient, "carol")
    form = {"account_id": carol, "kind": "movie", "title_id": "movie|tmdb:603", "state": "block"}
    page = tclient.get("/trakt/titles?q=matrix").text
    table = page[page.index('<tr id="trow-'):]
    assert 'name="layout" value="table"' in table.split("</tr>")[0]
    assert 'hx-target="closest tr"' in table.split("</tr>")[0]
    assert 'name="layout" value="cards"' in _cards(page)
    row = tclient.post("/trakt/rules", data={**form, "layout": "table"}, headers=HX).text
    assert row.lstrip().startswith('<tr id="trow-movie-movie-tmdb-603"') and "<li" not in row
    assert _pressed(row) == ["block"]
    card = tclient.post("/trakt/rules", data={**form, "layout": "cards"}, headers=HX).text
    assert card.lstrip().startswith('<li id="row-movie-movie-tmdb-603"') and "<tr" not in card
    odd = tclient.post("/trakt/rules", data={**form, "layout": "bogus"}, headers=HX).text
    assert odd.lstrip().startswith("<li")
    # without htmx the layout does not matter: back to the page
    plain = tclient.post("/trakt/rules", data={**form, "layout": "table",
                                               "next": "/trakt/titles?q=matrix&sort=year"})
    assert plain.status_code == 303
    assert plain.headers["location"] == "/trakt/titles?q=matrix&sort=year"


def test_rule_with_an_account_id_sqlite_cannot_bind_is_404(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    form = {"kind": "movie", "title_id": "movie|tmdb:603", "state": "block"}
    for huge in ("9" * 19, "9" * 30, "1" * 5000):
        assert tclient.post("/trakt/rules", data={**form, "account_id": huge}).status_code == 404


def test_search_alone_does_not_count_as_an_open_filter(tclient: TestClient) -> None:
    _seed(tclient)
    _account(tclient, "carol")
    page = tclient.get("/trakt/titles?q=matrix").text
    details = re.search(r'<details class="disclosure filters[^>]*>', page).group(0)
    assert " open" not in details
    assert 'class="filter-badge"' not in page and 'id="filter-badge" class="hidden"' in page
    assert "Remove filter: Search: matrix" in _chip_links(page)  # the chip stays
    both = tclient.get("/trakt/titles?q=matrix&type=movie").text
    assert " open" in re.search(r'<details class="disclosure filters[^>]*>', both).group(0)
    assert re.search(r'class="filter-badge">1<', both)
    # the htmx filter swap carries the same badge out of band
    hx = tclient.get("/trakt/titles?q=matrix", headers=HX).text
    assert 'id="filter-badge" class="hidden"' in hx


def test_chip_removal_moves_focus_to_the_result_count(tclient: TestClient) -> None:
    _seed(tclient)
    page = tclient.get("/trakt/titles?type=movie").text
    assert re.search(r'<p id="titles-count" tabindex="-1"[^>]*aria-live="polite"', page)
    js = (Path(__file__).parents[2] / "divanarr/web/static/js/app.js").read_text()
    block = js[js.index("// Filter chips"):]
    assert ".filter-chip" in block and ".filter-clear" in block
    assert "htmx:afterSettle" in block and 'getElementById("titles-count")' in block


def test_sort_selects_stay_until_the_table_shows_every_column(tclient: TestClient) -> None:
    """Year and first seen join the table at lg, so the sort selects stay up to lg."""
    _seed(tclient)
    _account(tclient, "carol")
    page = tclient.get("/trakt/titles").text
    sorter = re.search(r'<div class="([^"]*)">\s*<div class="filter-field">\s*<label for="f-sort"', page)
    classes = sorter.group(1).split()
    assert "lg:hidden" in classes and "md:hidden" not in classes
    sort = page[page.index('<select id="f-sort"'):]
    sort = sort[: sort.index("</select>")]
    assert 'value="year"' in sort and 'value="seen"' in sort
    assert page.count('class="sortable hidden lg:table-cell"') == 2
    assert page.count('hidden lg:table-cell">') >= 2
