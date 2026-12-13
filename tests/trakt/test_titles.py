from datetime import UTC, datetime, timedelta

import pytest

from divanarr.models import ExternalIds, Play, WatchFact
from divanarr.trakt.planner import INITIAL_DEFAULTS, Defaults, plan_account
from divanarr.trakt.titles import (
    RuleTitle,
    effective,
    filter_titles,
    list_titles,
    receives,
    rule_state,
    sort_titles,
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


def test_filter_titles_by_type_and_search() -> None:
    rows = _rows()
    common = dict(rules={}, defaults={}, enabled=set(), now=NOW)
    assert _names(filter_titles(rows, kind="movie", **common)) == {
        "The Matrix", "Amélie", "Zodiac", "1917"}
    assert _names(filter_titles(rows, kind="show", **common)) == {"Some Show", "Old Show"}
    assert len(filter_titles(rows, kind="bogus", **common)) == 6
    assert _names(filter_titles(rows, q="AMELIE", **common)) == {"Amélie"}


def _dated():
    """Titles with years and first-seen dates spread out, for the range filters and sorts."""
    def t(title_id, kind, title, year, days):
        return RuleTitle(title_id=title_id, kind=kind, title=title, year=year, poster=None,
                         tokens=frozenset({title_id}),
                         first_seen=None if days is None else NOW - timedelta(days=days))
    return [
        t("movie|tmdb:1", "movie", "Alpha", 1999, 3),
        t("movie|tmdb:2", "movie", "Bravo", 2010, 40),
        t("show|tvdb:3", "show", "Charlie", 2020, 200),
        t("movie|tmdb:4", "movie", "Delta", None, None),
        t("show|tvdb:5", "show", "Echo", 2010, 400),
    ]


def test_filter_titles_by_year_range_and_first_seen() -> None:
    rows = _dated()
    common = dict(rules={}, defaults={}, enabled=set(), now=NOW)
    assert _names(filter_titles(rows, year_from=2010, **common)) == {"Bravo", "Charlie", "Echo"}
    assert _names(filter_titles(rows, year_to=2010, **common)) == {"Alpha", "Bravo", "Echo"}
    assert _names(filter_titles(rows, year_from=2010, year_to=2010, **common)) == {"Bravo", "Echo"}
    assert _names(filter_titles(rows, seen_days=7, **common)) == {"Alpha"}
    assert _names(filter_titles(rows, seen_days=90, **common)) == {"Alpha", "Bravo"}
    assert _names(filter_titles(rows, seen_days=365, **common)) == {"Alpha", "Bravo", "Charlie"}


def test_filter_titles_by_account_state_and_unassigned() -> None:
    rows = _rows()
    rules = {
        1: {("show", "show|tvdb:5"): True, ("movie", "movie|tmdb:1949"): False},
        2: {("movie", "movie|tmdb:1949"): False},
    }
    base = dict(rules=rules, defaults={1: INITIAL_DEFAULTS}, now=NOW)
    unassigned = filter_titles(rows, unassigned=True, enabled={1, 2}, **base)
    assert _names(unassigned) == {"Old Show", "Zodiac"}
    # A disabled account receives nothing for this purpose.
    only_two = filter_titles(rows, unassigned=True, enabled={2}, **base)
    assert _names(only_two) == {"Old Show", "Zodiac", "Some Show"}
    sends = filter_titles(rows, account_states={1: True}, enabled={1, 2}, **base)
    assert _names(sends) == {"The Matrix", "Amélie", "1917", "Some Show"}
    blocks = filter_titles(rows, account_states={1: False}, enabled={1, 2}, **base)
    assert _names(blocks) == {"Zodiac", "Old Show"}
    both = filter_titles(rows, account_states={1: True, 2: False}, enabled={1, 2}, **base)
    assert _names(both) == {"Some Show"}


def test_filter_titles_all_stacked() -> None:
    rows = _dated()
    rules = {1: {("movie", "movie|tmdb:2"): False}}
    got = filter_titles(
        rows, kind="movie", q="a", year_from=1990, year_to=2015, seen_days=90,
        account_states={1: True}, unassigned=False, rules=rules,
        defaults={1: INITIAL_DEFAULTS}, enabled={1}, now=NOW,
    )
    assert _names(got) == {"Alpha"}  # Bravo is blocked for account 1
    assert filter_titles(rows, kind="movie", account_states={1: True}, unassigned=True,
                         rules=rules, defaults={}, enabled={1}, now=NOW) == []


def _order(rows):
    return [r.title for r in rows]


def test_sort_titles_each_key_both_directions() -> None:
    rows = _dated()
    s = lambda sort, d="asc": _order(sort_titles(rows, sort, d, {}, {}))  # noqa: E731
    assert s("title") == ["Alpha", "Bravo", "Charlie", "Delta", "Echo"]
    assert s("title", "desc") == ["Echo", "Delta", "Charlie", "Bravo", "Alpha"]
    assert s("kind") == ["Alpha", "Bravo", "Delta", "Charlie", "Echo"]
    assert s("kind", "desc") == ["Charlie", "Echo", "Alpha", "Bravo", "Delta"]
    # ties break on title ascending in either direction; a missing value goes last
    assert s("year") == ["Alpha", "Bravo", "Echo", "Charlie", "Delta"]
    assert s("year", "desc") == ["Charlie", "Bravo", "Echo", "Alpha", "Delta"]
    assert s("seen") == ["Echo", "Charlie", "Bravo", "Alpha", "Delta"]
    assert s("seen", "desc") == ["Alpha", "Bravo", "Charlie", "Echo", "Delta"]
    # anything unknown sorts by title
    assert s("bogus") == s("title") and s("acc") == s("title") and s("acc9") == s("title")
    assert s("bogus", "desc") == s("title", "desc")


def test_sort_titles_ties_break_on_title_then_id() -> None:
    def t(title_id, title):
        return RuleTitle(title_id=title_id, kind="movie", title=title, year=2000, poster=None,
                         tokens=frozenset({title_id}), first_seen=NOW)
    rows = [t("movie|tmdb:9", "Same"), t("movie|tmdb:1", "Same"), t("movie|tmdb:5", "Other")]
    ids = lambda sort, d: [r.title_id for r in sort_titles(rows, sort, d, {}, {})]  # noqa: E731
    for d in ("asc", "desc"):
        assert ids("year", d) == ["movie|tmdb:5", "movie|tmdb:1", "movie|tmdb:9"]
    assert ids("title", "desc") == ["movie|tmdb:1", "movie|tmdb:9", "movie|tmdb:5"]


def test_sort_titles_by_account_uses_the_effective_state() -> None:
    rows = _dated()
    rules = {1: {("movie", "movie|tmdb:2"): False, ("show", "show|tvdb:5"): True}}
    defaults = {1: INITIAL_DEFAULTS}
    asc = _order(sort_titles(rows, "acc1", "asc", rules, defaults))
    # Send first: the unruled movies (default Send) and Echo (rule Send), then Block
    assert asc == ["Alpha", "Delta", "Echo", "Bravo", "Charlie"]
    desc = _order(sort_titles(rows, "acc1", "desc", rules, defaults))
    assert desc == ["Bravo", "Charlie", "Alpha", "Delta", "Echo"]
    flipped = {1: Defaults(movie=False, show=True)}
    assert _order(sort_titles(rows, "acc1", "asc", {}, flipped)) == [
        "Charlie", "Echo", "Alpha", "Bravo", "Delta"]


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
    base = dict(rules={}, defaults=defaults, now=NOW)
    got = filter_titles(rows, account_states={2: True}, enabled={1, 2}, **base)
    assert _names(got) == {"Some Show", "Old Show"}
    unassigned = filter_titles(rows, unassigned=True, enabled={1, 2}, **base)
    assert _names(unassigned) == set()
    only_one = filter_titles(rows, unassigned=True, enabled={1}, **base)
    assert _names(only_one) == {"Some Show", "Old Show"}
