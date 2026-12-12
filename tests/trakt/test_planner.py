import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from divanarr.models import ExternalIds, Play, WatchFact
from divanarr.sources.tracearr import ACCOUNT_PREFIX
from divanarr.trakt import planner
from divanarr.trakt.client import Tokens
from divanarr.trakt.planner import Candidate, payload, plan_account
from divanarr.trakt.store import SentEntry, TraktAccount

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
BASELINE = datetime(2026, 1, 1, tzinfo=UTC)
WINDOW = timedelta(hours=24)

SOURCES = {
    "jellyfin:alice": "jellyfin",
    "plex:alice": "plex",
    "tracearr:t-alice": "tracearr",
}


def account() -> TraktAccount:
    return TraktAccount(
        id=1,
        username="alice",
        tokens=Tokens("access", "refresh", NOW + timedelta(days=30)),
        enabled=True,
        baseline_at=BASELINE,
        backlog_state="done",
    )


def movie(acct, title="Arrival", ids=None, watched_at=None, count=1) -> WatchFact:
    return WatchFact(
        account_id=acct,
        kind="movie",
        title=title,
        year=2016,
        ids=ExternalIds(tmdb=1) if ids is None else ids,
        season=None,
        episode=None,
        watched_at=watched_at,
        play_count=count,
        runtime_minutes=None,
        rating=None,
        poster=None,
        show_title=None,
    )


def episode(acct, season=1, ep=2, show_ids=None, watched_at=None, count=1, show="Show"):
    return WatchFact(
        account_id=acct,
        kind="episode",
        title=f"Episode {ep}",
        year=None,
        ids=ExternalIds(tvdb=100) if show_ids is None else show_ids,
        season=season,
        episode=ep,
        watched_at=watched_at,
        play_count=count,
        runtime_minutes=None,
        rating=None,
        poster=None,
        show_title=show,
    )


def play(play_id, kind="movie", ids=None, stopped=None, watched=True, season=None, ep=None):
    return Play(
        play_id=play_id,
        tracearr_user_id="t-alice",
        kind=kind,
        title="Arrival" if kind == "movie" else f"Episode {ep}",
        show_title=None if kind == "movie" else "Show",
        year=None,
        ids=(ExternalIds(tmdb=1) if kind == "movie" else ExternalIds(tvdb=100))
        if ids is None
        else ids,
        show_media_id=None,
        season=season,
        episode=ep,
        started_at=(stopped or NOW) - timedelta(hours=2),
        stopped_at=stopped,
        watched=watched,
    )


def ledger(entry_id, counts, sent_at, tokens=("movie|tmdb:1",), kind="movie", season=None, ep=None):
    return SentEntry(
        id=entry_id,
        kind=kind,
        tokens=frozenset(tokens),
        season=season,
        episode=ep,
        watched_at=sent_at,
        counts=dict(counts),
        origin="sync",
        sent_at=sent_at,
    )


def plan(facts=(), plays=(), rules=None, sent=(), mode="auto"):
    return plan_account(
        account(),
        list(facts),
        list(plays),
        SOURCES,
        rules or {},
        list(sent),
        WINDOW,
        NOW,
        mode,
    )


D = datetime(2026, 6, 10, 20, 0, tzinfo=UTC)


def test_movie_without_rule_sent_episode_without_rule_skipped():
    result = plan([movie("jellyfin:alice", watched_at=D), episode("jellyfin:alice", watched_at=D)])
    assert [c.title for c in result.send] == ["Arrival"]
    assert result.skipped == [("Show S01E02", "rule")]

    allowed = plan(
        [episode("jellyfin:alice", watched_at=D)],
        rules={("show", "show|tvdb:100"): True},
    )
    assert len(allowed.send) == 1
    cand = allowed.send[0]
    assert (cand.kind, cand.show_title, cand.season, cand.episode) == ("episode", "Show", 1, 2)
    assert cand.tokens == frozenset({"show|tvdb:100"})
    assert allowed.skipped == []


def test_block_wins_on_conflicting_rules():
    both = ExternalIds(tmdb=1, imdb="tt1")
    rules = {("movie", "movie|tmdb:1"): True, ("movie", "movie|imdb:tt1"): False}
    result = plan([movie("jellyfin:alice", ids=both, watched_at=D)], rules=rules)
    assert result.send == []
    assert result.skipped == [("Arrival", "rule")]

    show_ids = ExternalIds(tvdb=100, tmdb=5)
    show_rules = {("show", "show|tvdb:100"): True, ("show", "show|tmdb:5"): False}
    result = plan([episode("jellyfin:alice", show_ids=show_ids, watched_at=D)], rules=show_rules)
    assert result.send == []
    assert result.skipped == [("Show S01E02", "rule")]

    # A movie rule never applies to an episode, and vice versa.
    result = plan(
        [movie("jellyfin:alice", watched_at=D)], rules={("show", "movie|tmdb:1"): False}
    )
    assert len(result.send) == 1


def test_no_ids_skipped():
    result = plan(
        [
            movie("jellyfin:alice", title="Nomad", ids=ExternalIds(), watched_at=D),
            episode("plex:alice", season=3, ep=4, show_ids=ExternalIds(), watched_at=D),
        ],
        rules={},
    )
    assert result.send == []
    assert sorted(result.skipped) == [("Nomad", "no_ids"), ("Show S03E04", "no_ids")]


def test_first_send_uses_oldest_date_and_tracearr_stopped_at_precedence():
    jelly = D
    plex_date = D - timedelta(days=5)
    result = plan(
        [movie("jellyfin:alice", watched_at=jelly, count=2), movie("plex:alice", watched_at=plex_date)]
    )
    [cand] = result.send
    assert cand.watched_at == plex_date
    assert cand.counts == {"jellyfin": 2, "plex": 1, "_last": "plex"}
    assert cand.ledger_id is None
    assert cand.ids == ExternalIds(tmdb=1)
    assert result.count_updates == []

    stopped = D - timedelta(days=2)
    result = plan(
        [
            movie("jellyfin:alice", watched_at=D),
            movie("tracearr:t-alice", watched_at=D - timedelta(days=9)),
            movie("plex:alice", watched_at=D - timedelta(days=9)),
        ],
        plays=[
            play("p1", stopped=stopped),
            play("p2", stopped=D + timedelta(days=1)),
            play("p3", stopped=D - timedelta(days=20), watched=False),
        ],
    )
    [cand] = result.send
    assert cand.watched_at == stopped
    assert cand.counts == {"jellyfin": 1, "plex": 1, "tracearr": 2, "_last": "tracearr"}

    # Plays of accounts that are not sources are ignored entirely.
    foreign = play("p9", stopped=stopped)
    foreign = Play(**{**foreign.__dict__, "tracearr_user_id": "t-bob"})
    result = plan([movie("jellyfin:alice", watched_at=D)], plays=[foreign])
    assert result.send[0].watched_at == D
    assert "tracearr" not in result.send[0].counts

    result = plan([movie("jellyfin:alice", watched_at=None)])
    assert result.send[0].watched_at == NOW


def test_before_baseline_skipped_in_auto_returned_in_backlog():
    old = movie("jellyfin:alice", title="Old", ids=ExternalIds(tmdb=2), watched_at=BASELINE - timedelta(days=1))
    new = movie("jellyfin:alice", title="New", ids=ExternalIds(tmdb=3), watched_at=BASELINE + timedelta(days=1))

    auto = plan([old, new])
    assert [c.title for c in auto.send] == ["New"]
    assert auto.skipped == [("Old", "before_baseline")]

    backlog = plan([old, new], mode="backlog")
    assert [c.title for c in backlog.send] == ["Old"]
    assert backlog.count_updates == []
    assert all(reason != "before_baseline" for _, reason in backlog.skipped)


def test_mirror_increase_within_window_is_not_a_rewatch():
    entry = ledger(7, {"jellyfin": 1, "_last": "jellyfin"}, NOW - timedelta(hours=2))
    result = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=NOW - timedelta(hours=1))],
        sent=[entry],
    )
    assert result.send == []
    assert result.count_updates == [(7, {"jellyfin": 1, "plex": 1, "_last": "plex"})]
    assert result.skipped == []

    # Once recorded, a later refresh with the same counts does nothing.
    recorded = ledger(7, {"jellyfin": 1, "plex": 1, "_last": "plex"}, NOW - timedelta(hours=2))
    again = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=NOW - timedelta(hours=1))],
        sent=[recorded],
    )
    assert (again.send, again.count_updates, again.skipped) == ([], [], [])


def test_same_family_increase_is_a_rewatch():
    entry = ledger(7, {"jellyfin": 1, "_last": "jellyfin"}, NOW - timedelta(hours=2))
    newest = NOW - timedelta(hours=1)
    result = plan([movie("jellyfin:alice", watched_at=newest, count=2)], sent=[entry])
    [cand] = result.send
    assert cand.ledger_id == 7
    assert cand.watched_at == newest
    assert cand.counts == {"jellyfin": 2, "_last": "jellyfin"}
    assert result.count_updates == [(7, {"jellyfin": 2, "_last": "jellyfin"})]

    # Episodes: a new watched Tracearr play is a rewatch dated by its stopped_at.
    ep_entry = ledger(
        9,
        {"tracearr": 1, "_last": "tracearr"},
        NOW - timedelta(hours=3),
        tokens=("show|tvdb:100",),
        kind="episode",
        season=1,
        ep=2,
    )
    other_ep = ledger(
        10, {"tracearr": 5}, NOW - timedelta(hours=3), tokens=("show|tvdb:100",), kind="episode", season=1, ep=3
    )
    first, second = NOW - timedelta(days=3), NOW - timedelta(hours=1)
    result = plan(
        plays=[
            play("a", kind="episode", season=1, ep=2, stopped=first),
            play("b", kind="episode", season=1, ep=2, stopped=second),
        ],
        rules={("show", "show|tvdb:100"): True},
        sent=[ep_entry, other_ep],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (9, second)
    assert result.count_updates == [(9, {"tracearr": 2, "_last": "tracearr"})]


def test_mirror_after_window_is_a_rewatch():
    entry = ledger(7, {"jellyfin": 1, "_last": "jellyfin"}, NOW - timedelta(hours=30))
    plex_date = NOW - timedelta(hours=1)
    result = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=plex_date)],
        sent=[entry],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (7, plex_date)
    assert result.count_updates == [(7, {"jellyfin": 1, "plex": 1, "_last": "plex"})]


def test_two_family_increase_counts_once():
    entry = ledger(7, {"jellyfin": 1, "plex": 1, "_last": "plex"}, NOW - timedelta(days=5))
    j_date, p_date = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
    result = plan(
        [movie("jellyfin:alice", watched_at=j_date, count=2), movie("plex:alice", watched_at=p_date, count=2)],
        sent=[entry],
    )
    assert len(result.send) == 1
    assert result.send[0].watched_at == p_date
    assert len(result.count_updates) == 1
    entry_id, counts = result.count_updates[0]
    assert entry_id == 7
    assert {k: v for k, v in counts.items() if not k.startswith("_")} == {"jellyfin": 2, "plex": 2}

    # Max delta, not the sum: jellyfin +2 and plex +1 give two sends.
    result = plan(
        [movie("jellyfin:alice", watched_at=j_date, count=3), movie("plex:alice", watched_at=p_date, count=2)],
        sent=[entry],
    )
    assert len(result.send) == 2


def test_most_recent_ledger_entry_is_used():
    old = ledger(3, {"jellyfin": 5, "_last": "jellyfin"}, NOW - timedelta(days=40))
    new = ledger(4, {"jellyfin": 1, "_last": "jellyfin"}, NOW - timedelta(days=2))
    result = plan([movie("jellyfin:alice", watched_at=D, count=2)], sent=[old, new])
    assert [c.ledger_id for c in result.send] == [4]


def test_excluded_entry_never_sends_but_counts_update():
    entry = ledger(7, {"jellyfin": 1, "_excluded": 1, "_last": "jellyfin"}, NOW - timedelta(days=5))
    result = plan([movie("jellyfin:alice", watched_at=D, count=3)], sent=[entry])
    assert result.send == []
    assert result.count_updates == [(7, {"jellyfin": 3, "_excluded": 1, "_last": "jellyfin"})]


def test_payload_shapes_movies_and_shows():
    def cand(kind, ids, season=None, ep=None, when=D):
        return Candidate(
            kind=kind,
            title="t",
            show_title=None if kind == "movie" else "Show",
            tokens=frozenset(),
            ids=ids,
            season=season,
            episode=ep,
            watched_at=when,
            counts={},
            ledger_id=None,
        )

    body = payload(
        [
            cand("movie", ExternalIds(tmdb=1, imdb="tt1")),
            cand("movie", ExternalIds(tvdb=9, tmdb=-1, imdb="bad")),
            cand("episode", ExternalIds(tvdb=100), 1, 1),
            cand("episode", ExternalIds(tvdb=100), 1, 2, D + timedelta(hours=1)),
            cand("episode", ExternalIds(tvdb=100), 2, 1),
            cand("episode", ExternalIds(tmdb=7, imdb="tt7"), 1, 1),
        ]
    )
    stamp = "2026-06-10T20:00:00.000Z"
    assert body == {
        "movies": [
            {"ids": {"tmdb": 1, "imdb": "tt1"}, "watched_at": stamp},
            {"ids": {"tvdb": 9}, "watched_at": stamp},
        ],
        "shows": [
            {
                "ids": {"tvdb": 100},
                "seasons": [
                    {
                        "number": 1,
                        "episodes": [
                            {"number": 1, "watched_at": stamp},
                            {"number": 2, "watched_at": "2026-06-10T21:00:00.000Z"},
                        ],
                    },
                    {"number": 2, "episodes": [{"number": 1, "watched_at": stamp}]},
                ],
            },
            {
                "ids": {"tmdb": 7, "imdb": "tt7"},
                "seasons": [{"number": 1, "episodes": [{"number": 1, "watched_at": stamp}]}],
            },
        ],
    }
    assert payload([cand("movie", ExternalIds(tmdb=1))]) == {
        "movies": [{"ids": {"tmdb": 1}, "watched_at": stamp}]
    }


def test_tracearr_prefix_matches_source():
    assert planner.TRACEARR_PREFIX == ACCOUNT_PREFIX


def test_planner_is_pure():
    code = (
        "import sys, divanarr.trakt.planner\n"
        "bad = {'httpx', 'sqlite3', 'divanarr.db'} & set(sys.modules)\n"
        "assert not bad, bad\n"
    )
    root = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-c", code], check=True, cwd=root)
