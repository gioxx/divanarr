from datetime import UTC, datetime, timedelta

import pytest

from divanarr.models import ExternalIds, Play, WatchFact
from divanarr.trakt.planner import INITIAL_DEFAULTS, Defaults, plan_account
from divanarr.trakt.titles import (
    NEW_WINDOW,
    effective,
    filter_titles,
    letter_of,
    list_titles,
    receives,
    rule_state,
    tokens_of,
)

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
SOURCES = {"jf-alice": "jellyfin", "plex-bob": "plex", "tracearr:u1": "tracearr"}


def fact(account, kind, title, ids, when, show=None, season=None, episode=None, poster=None,
         year=None):
    return WatchFact(
        account_id=account, kind=kind, title=title, year=year, ids=ids, season=season,
        episode=episode, watched_at=when, play_count=1, runtime_minutes=None, rating=None,
        poster=poster, show_title=show,
    )


def play(kind, title, ids, stopped, show=None, season=None, episode=None, watched=True):
    return Play(
        play_id=f"p-{title}-{stopped}", tracearr_user_id="u1", kind=kind, title=title,
        show_title=show, year=None, ids=ids, show_media_id=None, season=season,
        episode=episode, started_at=stopped - timedelta(hours=1), stopped_at=stopped,
        watched=watched,
    )


def test_list_titles_merges_ids_across_sources_and_namespaces() -> None:
    facts = [
        fact("jf-alice", "movie", "The Matrix", ExternalIds(tmdb=603), NOW - timedelta(days=9),
             poster="p1", year=1999),
        fact("plex-bob", "movie", "The Matrix", ExternalIds(tmdb=603, imdb="tt0133093"),
             NOW - timedelta(days=3)),
        fact("jf-alice", "episode", "Pilot", ExternalIds(tvdb=5), NOW - timedelta(days=2),
             show="Some Show", season=1, episode=1),
        fact("jf-alice", "episode", "Two", ExternalIds(tvdb=5), NOW - timedelta(days=1),
             show="Some Show", season=1, episode=2),
        fact("other", "movie", "Not a source", ExternalIds(tmdb=1), NOW),
    ]
    plays = [play("movie", "The Matrix", ExternalIds(imdb="tt0133093"), NOW - timedelta(days=20))]
    rows = list_titles(facts, plays, SOURCES)
    assert [(r.kind, r.title) for r in rows] == [("show", "Some Show"), ("movie", "The Matrix")]
    show, matrix = rows  # alphabetical
    assert matrix.tokens == {"movie|tmdb:603", "movie|imdb:tt0133093"}
    assert matrix.title_id == "movie|imdb:tt0133093"
    assert matrix.year == 1999 and matrix.poster == "p1"
    assert matrix.first_seen == NOW - timedelta(days=20)  # the play's stopped_at is the oldest
    assert show.tokens == {"show|tvdb:5"} and show.first_seen == NOW - timedelta(days=2)


def test_list_titles_skips_unwatched_plays_and_titles_without_ids() -> None:
    facts = [fact("jf-alice", "movie", "No ids", ExternalIds(), NOW)]
    plays = [play("movie", "Unseen", ExternalIds(tmdb=7), NOW, watched=False)]
    assert list_titles(facts, plays, SOURCES) == []


def test_tokens_of_resolves_a_title_id_to_every_token() -> None:
    rows = list_titles(
        [fact("jf-alice", "movie", "M", ExternalIds(tmdb=1, imdb="tt0000001"), NOW)], [], SOURCES
    )
    assert tokens_of(rows, "movie", rows[0].title_id) == rows[0].tokens
    assert tokens_of(rows, "show", rows[0].title_id) is None
    assert tokens_of(rows, "movie", "movie|tmdb:999") is None


@pytest.mark.parametrize(
    ("kind", "rules", "state", "gets"),
    [
        ("movie", {}, "default", True),
        ("show", {}, "default", False),
        ("movie", {("movie", "a"): True}, "send", True),
        ("show", {("show", "a"): True}, "send", True),
        ("movie", {("movie", "a"): False}, "block", False),
        ("show", {("show", "a"): True, ("show", "b"): False}, "block", False),  # block wins
        ("movie", {("show", "a"): False}, "default", True),  # other namespace is ignored
    ],
)
def test_rule_state_and_receives_follow_planner_semantics(kind, rules, state, gets) -> None:
    tokens = frozenset({"a", "b"})
    assert rule_state(kind, tokens, rules) == state
    assert receives(kind, tokens, rules, INITIAL_DEFAULTS) is gets


def test_receives_agrees_with_the_planner() -> None:
    from divanarr.trakt.store import TraktAccount
    from divanarr.trakt.client import Tokens

    account = TraktAccount(1, "carol", Tokens("a", "r", NOW), True, NOW - timedelta(days=400),
                           "none")
    facts = [
        fact("jf-alice", "movie", "M", ExternalIds(tmdb=1), NOW - timedelta(days=1)),
        fact("jf-alice", "movie", "Blocked", ExternalIds(tmdb=2), NOW - timedelta(days=1)),
        fact("jf-alice", "episode", "E", ExternalIds(tvdb=3), NOW - timedelta(days=1),
             show="S", season=1, episode=1),
        # A second show whose episodes carry different token subsets; one rule covers it.
        fact("jf-alice", "episode", "X1", ExternalIds(tvdb=8), NOW - timedelta(days=1),
             show="Split", season=1, episode=1),
        fact("jf-alice", "episode", "X2", ExternalIds(tmdb=9), NOW - timedelta(days=1),
             show="Split", season=1, episode=2),
        fact("jf-alice", "episode", "X3", ExternalIds(tvdb=8, tmdb=9), NOW - timedelta(days=1),
             show="Split", season=1, episode=3),
    ]
    rules = {("movie", "movie|tmdb:2"): False, ("show", "show|tvdb:8"): True}
    plan = plan_account(account, facts, [], SOURCES, rules, [], timedelta(hours=24), NOW, "auto")
    sent = {c.title for c in plan.send}
    rows = {r.title: r for r in list_titles(facts, [], SOURCES)}
    assert receives("show", rows["Split"].tokens, rules, account.defaults) is True
    assert {"X1", "X2", "X3"} <= sent  # the planner sends every episode of it
    assert receives("show", rows["S"].tokens, rules, account.defaults) is False and "E" not in sent
    assert receives("movie", rows["Blocked"].tokens, rules, account.defaults) is False and "Blocked" not in sent
    assert receives("movie", rows["M"].tokens, rules, account.defaults) is True and "M" in sent


def test_letter_of() -> None:
    assert letter_of("The Matrix") == "T"
    assert letter_of("Amélie") == "A"
    assert letter_of("1917") == "#"
    assert letter_of('"Quoted"') == "Q"
    assert letter_of("") == "#"


def _rows():
    facts = [
        fact("jf-alice", "movie", "The Matrix", ExternalIds(tmdb=603), NOW - timedelta(hours=3)),
        fact("jf-alice", "movie", "Amélie", ExternalIds(tmdb=194), NOW - timedelta(days=100)),
        fact("jf-alice", "movie", "Zodiac", ExternalIds(tmdb=1949), NOW - timedelta(days=100)),
        fact("jf-alice", "movie", "1917", ExternalIds(tmdb=5), NOW - timedelta(days=100)),
        fact("jf-alice", "episode", "Pilot", ExternalIds(tvdb=5), NOW - timedelta(days=2),
             show="Some Show", season=1, episode=1),
        fact("jf-alice", "episode", "Pilot", ExternalIds(tvdb=6), NOW - timedelta(days=100),
             show="Old Show", season=1, episode=1),
    ]
    return list_titles(facts, [], SOURCES)


def _names(rows):
    return {r.title for r in rows}


def test_filter_titles_by_type_letter_and_search() -> None:
    rows = _rows()
    common = dict(account_id=None, mode="all", rules={}, defaults={}, enabled=set(), now=NOW)
    assert _names(filter_titles(rows, kind="movie", **common)) == {
        "The Matrix", "Amélie", "Zodiac", "1917"}
    assert _names(filter_titles(rows, kind="show", **common)) == {"Some Show", "Old Show"}
    assert _names(filter_titles(rows, kind="all", letter="A", **common)) == {"Amélie"}
    assert _names(filter_titles(rows, kind="all", letter="#", **common)) == {"1917"}
    assert _names(filter_titles(rows, kind="all", q="AMELIE", **common)) == {"Amélie"}


def test_filter_titles_unassigned_new_and_account() -> None:
    rows = _rows()
    rules = {
        1: {("show", "show|tvdb:5"): True, ("movie", "movie|tmdb:1949"): False},
        2: {("movie", "movie|tmdb:1949"): False},
    }
    base = dict(kind="all", rules=rules, defaults={1: INITIAL_DEFAULTS}, now=NOW)
    unassigned = filter_titles(rows, mode="unassigned", account_id=None, enabled={1, 2}, **base)
    assert _names(unassigned) == {"Old Show", "Zodiac"}
    # A disabled account receives nothing for this purpose.
    only_two = filter_titles(rows, mode="unassigned", account_id=None, enabled={2}, **base)
    assert _names(only_two) == {"Old Show", "Zodiac", "Some Show"}
    new = filter_titles(rows, mode="new", account_id=None, enabled={1, 2}, **base)
    assert _names(new) == {"The Matrix"}  # Some Show is recent but has a rule
    got = filter_titles(rows, mode="all", account_id=1, enabled={1, 2}, **base)
    assert _names(got) == {"The Matrix", "Amélie", "1917", "Some Show"}
    assert NEW_WINDOW == timedelta(days=14)


@pytest.mark.parametrize(
    ("kind", "rules", "defaults", "gets"),
    [
        ("movie", {}, Defaults(movie=False, show=True), False),
        ("show", {}, Defaults(movie=False, show=True), True),
        ("movie", {("movie", "a"): True}, Defaults(movie=False, show=False), True),
        ("show", {("show", "b"): False}, Defaults(movie=True, show=True), False),
    ],
)
def test_receives_falls_back_to_the_account_defaults(kind, rules, defaults, gets) -> None:
    tokens = frozenset({"a", "b"})
    assert receives(kind, tokens, rules, defaults) is gets
    assert effective(kind, tokens, rules, defaults) is gets
    # The explicit rule state does not depend on the defaults.
    expected = "default" if not rules else ("send" if all(rules.values()) else "block")
    assert rule_state(kind, tokens, rules) == expected


def test_filter_titles_uses_each_account_defaults() -> None:
    rows = _rows()
    # Account 2 sends shows by default and blocks movies; account 1 keeps the initial ones.
    defaults = {1: INITIAL_DEFAULTS, 2: Defaults(movie=False, show=True)}
    base = dict(kind="all", rules={}, defaults=defaults, now=NOW)
    got = filter_titles(rows, mode="all", account_id=2, enabled={1, 2}, **base)
    assert _names(got) == {"Some Show", "Old Show"}
    unassigned = filter_titles(rows, mode="unassigned", account_id=None, enabled={1, 2}, **base)
    assert _names(unassigned) == set()
    only_one = filter_titles(rows, mode="unassigned", account_id=None, enabled={1}, **base)
    assert _names(only_one) == {"Some Show", "Old Show"}
