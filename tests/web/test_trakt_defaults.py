"""Settings card for the per-account Trakt defaults (POST /settings/trakt-defaults)."""

import re
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens

NOW = datetime.now(UTC)
TOKENS = Tokens("access-secret-123", "refresh-secret-456", NOW + timedelta(days=30))
HX = {"HX-Request": "true"}
URL = "/settings/trakt-defaults"


def _fact(kind, title, ids, show=None):
    return WatchFact(
        account_id="jf-alice", kind=kind, title=title, year=None, ids=ids,
        season=1 if show else None, episode=1 if show else None,
        watched_at=NOW - timedelta(days=3), play_count=1, runtime_minutes=None, rating=None,
        poster=None, show_title=show,
    )


def _seed(client: TestClient) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    state.repo.replace_facts(
        "jf-alice",
        [
            _fact("movie", "The Matrix", ExternalIds(tmdb=603)),
            _fact("movie", "Zodiac", ExternalIds(tmdb=1949)),
            _fact("episode", "Pilot", ExternalIds(tvdb=5), show="Some Show"),
        ],
    )
    state.people.sync_new_accounts()


def _account(client: TestClient, name: str) -> int:
    return client.app.state.trakt_store.add_account(name, TOKENS, baseline_at=NOW)


def _card(html: str) -> str | None:
    m = re.search(r'<section id="trakt-defaults".*?</section>', html, re.S)
    return m.group(0) if m else None


def _pressed(html: str) -> list[tuple[str, str]]:
    """(kind, send) of each pressed segment, in document order."""
    out = []
    for form in re.findall(r"<form[^>]*/settings/trakt-defaults.*?</form>", html, re.S):
        kind = re.search(r'name="kind" value="(\w+)"', form).group(1)
        for tag in re.findall(r'<button[^>]*name="send"[^>]*>', form):
            if 'aria-pressed="true"' in tag:
                out.append((kind, re.search(r'value="(\d)"', tag).group(1)))
    return out


def test_card_hidden_without_trakt(client: TestClient) -> None:
    assert _card(client.get("/settings").text) is None
    assert client.post(URL, data={"account_id": "1", "kind": "movie", "send": "0"}).status_code == 404


def test_card_hidden_without_accounts(tclient: TestClient) -> None:
    assert _card(tclient.get("/settings").text) is None


def test_card_lists_accounts_with_their_defaults(tclient: TestClient) -> None:
    carol = _account(tclient, "carol")
    _account(tclient, "dave")
    tclient.app.state.trakt_store.set_default(carol, "show", True, [])
    card = _card(tclient.get("/settings").text)
    assert card is not None
    assert "Trakt defaults" in card and "carol" in card and "dave" in card
    assert "<table" in card and "Movies" in card and "Shows" in card
    # carol: movies Send, shows Send; dave: the initial movies Send, shows Block
    assert _pressed(card) == [("movie", "1"), ("show", "1"), ("movie", "1"), ("show", "0")]
    assert card.count('role="group"') == 4
    assert re.search(r'role="group" aria-label="[^"]*carol[^"]*"', card)
    assert "style=" not in card and not re.search(r"\son[a-z]+=", card)


def test_card_strings_are_translated(tclient: TestClient) -> None:
    _account(tclient, "carol")
    tclient.cookies.set("lang", "it")
    card = _card(tclient.get("/settings").text)
    assert card is not None
    for word in ("Trakt: predefiniti", "Film", "Serie", "Invia", "Blocca"):
        assert word in card


def test_post_changes_default_and_pins_known_titles(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    dave = _account(tclient, "dave")
    store.set_rule(carol, "movie", frozenset({"movie|tmdb:1949"}), False)  # explicit: kept
    resp = tclient.post(URL, data={"account_id": str(carol), "kind": "movie", "send": "0"})
    assert resp.status_code == 303 and resp.headers["location"] == "/settings"
    assert store.get_account(carol).defaults.movie is False
    # The Matrix was sent by default: it keeps being sent; Zodiac keeps its own rule
    assert store.rules(carol) == {
        ("movie", "movie|tmdb:603"): True,
        ("movie", "movie|tmdb:1949"): False,
    }
    assert store.rules(dave) == {} and store.get_account(dave).defaults.movie is True


def test_post_pins_titles_hidden_by_the_library_filter(tclient: TestClient) -> None:
    _seed(tclient)
    tclient.post("/settings/library", data={"hide_missing": "1"})
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    tclient.post(URL, data={"account_id": str(carol), "kind": "show", "send": "1"})
    assert store.rules(carol) == {("show", "show|tvdb:5"): False}


def test_htmx_post_swaps_the_card(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    resp = tclient.post(URL, data={"account_id": str(carol), "kind": "show", "send": "1"},
                        headers=HX)
    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert _card(resp.text) is not None
    assert _pressed(resp.text) == [("movie", "1"), ("show", "1")]
    assert store.get_account(carol).defaults.show is True


def test_invalid_kind_or_send_is_400(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    base = {"account_id": str(carol), "kind": "movie", "send": "0"}
    bad = (
        {**base, "kind": "episode"}, {**base, "kind": ""}, {**base, "send": "2"},
        {**base, "send": "true"}, {**base, "send": ""}, {**base, "account_id": "x"},
        {"kind": "movie", "send": "0"},
    )
    for data in bad:
        assert tclient.post(URL, data=data).status_code == 400, data
        assert tclient.post(URL, data=data, headers=HX).status_code == 400, data
    assert store.get_account(carol).defaults.movie is True


def test_unknown_account_is_404(tclient: TestClient) -> None:
    _account(tclient, "carol")
    resp = tclient.post(URL, data={"account_id": "999", "kind": "movie", "send": "0"})
    assert resp.status_code == 404


def test_account_id_too_large_for_sqlite_is_404(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    for huge in ("9" * 19, "9" * 25, str(2**63), "1" * 5000):
        for headers in ({}, HX):
            resp = tclient.post(URL, data={"account_id": huge, "kind": "movie", "send": "0"},
                                headers=headers)
            assert resp.status_code in (400, 404), huge
    assert store.get_account(carol).defaults.movie is True


def test_cross_site_post_is_403(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    carol = _account(tclient, "carol")
    resp = tclient.post(
        URL, data={"account_id": str(carol), "kind": "movie", "send": "0"},
        headers={"Origin": "https://evil.example.local", "Sec-Fetch-Site": "cross-site"},
    )
    assert resp.status_code == 403
    assert store.get_account(carol).defaults.movie is True
