import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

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


def ledger(
    entry_id,
    counts,
    sent_at,
    tokens=("movie|tmdb:1",),
    kind="movie",
    season=None,
    ep=None,
    origin="sync",
    watched_at=None,
):
    return SentEntry(
        id=entry_id,
        kind=kind,
        tokens=frozenset(tokens),
        season=season,
        episode=ep,
        watched_at=sent_at if watched_at is None else watched_at,
        counts=dict(counts),
        origin=origin,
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


def test_show_rule_on_one_token_applies_to_every_episode_of_the_show():
    # The episodes carry different subsets of the show's ids; S1E3 links them into one show.
    facts = [
        episode("jellyfin:alice", ep=1, show_ids=ExternalIds(tvdb=100), watched_at=D),
        episode("jellyfin:alice", ep=2, show_ids=ExternalIds(tmdb=7), watched_at=D),
        episode("jellyfin:alice", ep=3, show_ids=ExternalIds(tvdb=100, tmdb=7), watched_at=D),
    ]
    allowed = plan(facts, rules={("show", "show|tvdb:100"): True})
    assert sorted(c.episode for c in allowed.send) == [1, 2, 3]
    blocked = plan(facts, rules={("show", "show|tmdb:7"): False, ("show", "show|tvdb:100"): True})
    assert blocked.send == []
    assert sorted(n for n, why in blocked.skipped if why == "rule") == [
        "Show S01E01", "Show S01E02", "Show S01E03"]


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

    # Deduplicated per observation key, not per display name: the same
    # id-less movie on two servers is one skip, while an id-less remake that
    # shares its name with a planned title is still listed.
    remake = WatchFact(**{**movie("plex:alice", ids=ExternalIds(), watched_at=D).__dict__, "year": 1999})
    result = plan(
        [
            movie("jellyfin:alice", title="Nomad", ids=ExternalIds(), watched_at=D),
            movie("plex:alice", title="Nomad", ids=ExternalIds(), watched_at=D),
            movie("jellyfin:alice", watched_at=D),
            remake,
        ]
    )
    assert [c.title for c in result.send] == ["Arrival"]
    assert sorted(result.skipped) == [("Arrival", "no_ids"), ("Nomad", "no_ids")]


def test_first_send_uses_oldest_date_and_tracearr_stopped_at_precedence():
    jelly = D
    plex_date = D - timedelta(days=5)
    result = plan(
        [movie("jellyfin:alice", watched_at=jelly, count=2), movie("plex:alice", watched_at=plex_date)]
    )
    [cand] = result.send
    assert cand.watched_at == plex_date
    assert cand.counts == {"jellyfin": 2, "plex": 1, "_view": "jellyfin,plex"}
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
    assert cand.counts == {"jellyfin": 1, "plex": 1, "tracearr": 2, "_view": "jellyfin,plex,tracearr"}

    # Plays of accounts that are not sources are ignored entirely.
    foreign = play("p9", stopped=stopped)
    foreign = Play(**{**foreign.__dict__, "tracearr_user_id": "t-bob"})
    result = plan([movie("jellyfin:alice", watched_at=D)], plays=[foreign])
    assert result.send[0].watched_at == D
    assert "tracearr" not in result.send[0].counts



def test_undated_first_send_is_before_baseline_in_auto_and_now_in_backlog():
    undated = movie("jellyfin:alice", watched_at=None)
    auto = plan([undated])
    assert auto.send == []
    assert auto.skipped == [("Arrival", "before_baseline")]
    [held] = auto.hold
    assert (held.watched_at, held.ledger_id) == (NOW, None)

    backlog = plan([undated], mode="backlog")
    [cand] = backlog.send
    assert (cand.watched_at, cand.ledger_id) == (NOW, None)
    assert backlog.hold == []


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
    entry = ledger(7, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(hours=2))
    result = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=NOW - timedelta(hours=1))],
        sent=[entry],
    )
    assert result.send == []
    assert result.count_updates == [(7, {"jellyfin": 1, "plex": 1, "_view": "jellyfin,plex"})]
    assert result.skipped == []

    # Once recorded, a later refresh with the same counts does nothing.
    recorded = ledger(
        7, {"jellyfin": 1, "plex": 1, "_view": "jellyfin,plex"}, NOW - timedelta(hours=2)
    )
    again = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=NOW - timedelta(hours=1))],
        sent=[recorded],
    )
    assert (again.send, again.count_updates, again.skipped) == ([], [], [])


def test_same_family_increase_is_a_rewatch():
    entry = ledger(7, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(hours=2))
    newest = NOW - timedelta(hours=1)
    result = plan([movie("jellyfin:alice", watched_at=newest, count=2)], sent=[entry])
    [cand] = result.send
    assert cand.ledger_id == 7
    assert cand.watched_at == newest
    assert cand.counts == {"jellyfin": 2, "_view": "jellyfin"}
    assert result.count_updates == [(7, {"jellyfin": 2, "_view": "jellyfin"})]

    # Episodes: a new watched Tracearr play is a rewatch dated by its stopped_at.
    ep_entry = ledger(
        9,
        {"tracearr": 1, "_view": "tracearr"},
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
    assert result.count_updates == [(9, {"tracearr": 2, "_view": "tracearr"})]


def test_mirror_after_window_is_a_rewatch():
    entry = ledger(7, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(hours=30))
    plex_date = NOW - timedelta(hours=1)
    result = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=plex_date)],
        sent=[entry],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (7, plex_date)
    assert result.count_updates == [(7, {"jellyfin": 1, "plex": 1, "_view": "plex"})]


def test_two_family_increase_counts_once():
    entry = ledger(7, {"jellyfin": 1, "plex": 1, "_view": "jellyfin,plex"}, NOW - timedelta(days=5))
    # Jellyfin is the real watch; Plex got the mirror copy, dated later.
    j_date, p_date = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
    result = plan(
        [movie("jellyfin:alice", watched_at=j_date, count=2), movie("plex:alice", watched_at=p_date, count=2)],
        sent=[entry],
    )
    assert len(result.send) == 1
    assert result.send[0].watched_at == j_date
    assert len(result.count_updates) == 1
    entry_id, counts = result.count_updates[0]
    assert entry_id == 7
    assert {k: v for k, v in counts.items() if not k.startswith("_")} == {"jellyfin": 2, "plex": 2}

    assert counts["_view"] == "jellyfin,plex"

    # Max delta, not the sum, capped by the distinct dates of the grown family:
    # jellyfin +2 and plex +1 with one Jellyfin date give a single send.
    result = plan(
        [movie("jellyfin:alice", watched_at=j_date, count=3), movie("plex:alice", watched_at=p_date, count=2)],
        sent=[entry],
    )
    assert [c.watched_at for c in result.send] == [j_date]


def test_rewatch_sends_capped_by_distinct_dates():
    entry = ledger(7, {"tracearr": 1, "_view": "tracearr"}, NOW - timedelta(days=5))
    d1, d2, d3 = NOW - timedelta(days=9), NOW - timedelta(days=2), NOW - timedelta(days=1)
    result = plan(plays=[play("a", stopped=d1), play("b", stopped=d2), play("c", stopped=d3)], sent=[entry])
    assert sorted(c.watched_at for c in result.send) == [d2, d3]
    assert {c.ledger_id for c in result.send} == {7}
    # Three plays sharing one stopped_at are one distinct date: one send.
    result = plan(plays=[play("a", stopped=d3), play("b", stopped=d3), play("c", stopped=d3)], sent=[entry])
    assert [c.watched_at for c in result.send] == [d3]


def test_pre_baseline_title_held_then_rewatch_sent():
    old_date = BASELINE - timedelta(days=10)
    run1 = plan([movie("jellyfin:alice", watched_at=old_date)])
    assert run1.send == []
    assert run1.skipped == [("Arrival", "before_baseline")]
    [held] = run1.hold
    assert held.ledger_id is None
    assert held.watched_at == old_date
    assert held.counts == {"jellyfin": 1, "_view": "jellyfin"}
    assert held.tokens == frozenset({"movie|tmdb:1"})

    # Task 6 records the hold as a baseline ledger row, without any POST.
    baseline_row = ledger(
        5, held.counts, NOW - timedelta(days=3), tokens=held.tokens, origin="baseline"
    )
    rewatched = NOW - timedelta(hours=1)
    run2 = plan([movie("jellyfin:alice", watched_at=rewatched, count=2)], sent=[baseline_row])
    [cand] = run2.send
    assert (cand.ledger_id, cand.watched_at) == (5, rewatched)
    assert run2.hold == []
    assert run2.skipped == []
    assert run2.count_updates == [(5, {"jellyfin": 2, "_view": "jellyfin"})]

    # Nothing grew: a held title stays quiet.
    quiet = plan([movie("jellyfin:alice", watched_at=old_date)], sent=[baseline_row])
    assert (quiet.send, quiet.hold, quiet.count_updates, quiet.skipped) == ([], [], [], [])


def test_backlog_returns_baseline_entries():
    old_date = BASELINE - timedelta(days=10)
    stopped = BASELINE - timedelta(days=4)
    baseline_row = ledger(5, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=3), origin="baseline")
    excluded = ledger(
        6,
        {"jellyfin": 1, "_excluded": 1, "_view": "jellyfin"},
        NOW - timedelta(days=3),
        tokens=("movie|tmdb:2",),
        origin="baseline",
    )
    synced = ledger(8, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=3), tokens=("movie|tmdb:3",))
    facts = [
        movie("jellyfin:alice", watched_at=old_date),
        movie("jellyfin:alice", title="Skipped", ids=ExternalIds(tmdb=2), watched_at=old_date),
        movie("jellyfin:alice", title="Synced", ids=ExternalIds(tmdb=3), watched_at=old_date),
        movie("jellyfin:alice", title="Fresh", ids=ExternalIds(tmdb=4), watched_at=old_date),
    ]
    result = plan(facts, plays=[play("p", stopped=stopped)], sent=[baseline_row, excluded, synced], mode="backlog")
    by_title = {c.title: c for c in result.send}
    assert set(by_title) == {"Arrival", "Fresh"}
    assert (by_title["Arrival"].ledger_id, by_title["Arrival"].watched_at) == (5, stopped)
    assert (by_title["Fresh"].ledger_id, by_title["Fresh"].watched_at) == (None, old_date)
    assert result.count_updates == []
    assert result.hold == []

    # Without dated observations, the baseline row's own stored date is used.
    no_obs = plan([movie("jellyfin:alice", ids=ExternalIds(tmdb=1), watched_at=None)], sent=[baseline_row], mode="backlog")
    assert [(c.ledger_id, c.watched_at) for c in no_obs.send] == [(5, baseline_row.watched_at)]


def test_backlog_keeps_baseline_entry_after_rewatch_row():
    held_date = BASELINE - timedelta(days=30)
    baseline_row = ledger(
        1, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=5), origin="baseline", watched_at=held_date
    )
    rewatch_row = ledger(2, {"jellyfin": 2, "_view": "jellyfin"}, NOW - timedelta(days=2))
    facts = [movie("jellyfin:alice", watched_at=NOW - timedelta(days=2), count=3)]
    result = plan(facts, sent=[baseline_row, rewatch_row], mode="backlog")
    [cand] = result.send
    assert cand.ledger_id == 1
    assert cand.counts == {"jellyfin": 1, "_view": "jellyfin"}
    assert cand.watched_at == held_date
    assert (result.count_updates, result.hold) == ([], [])


def test_rewatch_on_family_counted_at_first_send_is_sent():
    j_date, p_date = NOW - timedelta(hours=8), NOW - timedelta(hours=7)
    first = plan([movie("jellyfin:alice", watched_at=j_date), movie("plex:alice", watched_at=p_date)])
    [sent] = first.send
    assert sent.counts == {"jellyfin": 1, "plex": 1, "_view": "jellyfin,plex"}

    entry = ledger(7, sent.counts, NOW - timedelta(hours=6), watched_at=sent.watched_at)
    plex_again = NOW - timedelta(hours=1)
    result = plan(
        [movie("jellyfin:alice", watched_at=j_date), movie("plex:alice", watched_at=plex_again, count=2)],
        sent=[entry],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (7, plex_again)
    assert result.count_updates == [(7, {"jellyfin": 1, "plex": 2, "_view": "plex"})]


def test_new_family_with_old_history_is_absorbed():
    old_date = BASELINE - timedelta(days=30)
    hold_row = ledger(
        5, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=3), origin="baseline", watched_at=old_date
    )
    plays = [play("a", stopped=BASELINE - timedelta(days=40)), play("b", stopped=BASELINE - timedelta(days=20))]
    result = plan([movie("jellyfin:alice", watched_at=old_date)], plays=plays, sent=[hold_row])
    assert result.send == []
    assert result.count_updates == [(5, {"jellyfin": 1, "tracearr": 2, "_view": "tracearr"})]

    # A grown family with no dates at all sends once, dated now.
    result = plan(
        [movie("jellyfin:alice", watched_at=old_date), movie("plex:alice", watched_at=None)], sent=[hold_row]
    )
    assert [(c.ledger_id, c.watched_at) for c in result.send] == [(5, NOW)]


def test_rewatch_send_count_follows_primary_family():
    entry = ledger(
        7,
        {"tracearr": 2, "jellyfin": 1, "_view": "tracearr"},
        NOW - timedelta(days=5),
        watched_at=NOW - timedelta(days=9),
    )
    new_play = NOW - timedelta(hours=4)
    plays = [play("a", stopped=NOW - timedelta(days=9)), play("b", stopped=NOW - timedelta(days=6)), play("c", stopped=new_play)]
    result = plan([movie("jellyfin:alice", watched_at=NOW - timedelta(hours=3), count=4)], plays=plays, sent=[entry])
    assert [(c.ledger_id, c.watched_at) for c in result.send] == [(7, new_play)]


def test_same_day_rewatch_after_mirror_is_sent():
    sent_at = NOW - timedelta(hours=3)
    entry = ledger(7, {"jellyfin": 1, "_view": "jellyfin"}, sent_at)
    mirror = plan(
        [movie("jellyfin:alice", watched_at=D), movie("plex:alice", watched_at=NOW - timedelta(hours=2))],
        sent=[entry],
    )
    assert mirror.send == []
    [(entry_id, counts)] = mirror.count_updates
    assert counts == {"jellyfin": 1, "plex": 1, "_view": "jellyfin,plex"}

    absorbed = ledger(7, counts, sent_at)
    again = NOW - timedelta(minutes=30)
    result = plan(
        [movie("jellyfin:alice", watched_at=again, count=2), movie("plex:alice", watched_at=NOW - timedelta(hours=2))],
        sent=[absorbed],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (7, again)
    assert result.count_updates == [(7, {"jellyfin": 2, "plex": 1, "_view": "jellyfin"})]


def test_blocked_title_with_entry_absorbs_counts():
    entry = ledger(7, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=5))
    rules = {("movie", "movie|tmdb:1"): False}
    result = plan([movie("jellyfin:alice", watched_at=D, count=2)], rules=rules, sent=[entry])
    assert result.send == []
    assert result.skipped == [("Arrival", "rule")]
    assert result.count_updates == [(7, {"jellyfin": 2, "_view": "jellyfin"})]

    no_entry = plan([movie("jellyfin:alice", watched_at=D, count=2)], rules=rules)
    assert (no_entry.send, no_entry.count_updates, no_entry.hold) == ([], [], [])


def test_entry_without_id_is_an_error():
    entry = ledger(None, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=5))
    with pytest.raises(RuntimeError):
        plan([movie("jellyfin:alice", watched_at=D, count=2)], sent=[entry])
    with pytest.raises(RuntimeError):
        plan([movie("jellyfin:alice", watched_at=BASELINE - timedelta(days=9))],
             sent=[ledger(None, {"jellyfin": 1}, NOW, origin="baseline")], mode="backlog")


def test_most_recent_ledger_entry_is_used():
    old = ledger(3, {"jellyfin": 5, "_view": "jellyfin"}, NOW - timedelta(days=40))
    new = ledger(4, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=2))
    result = plan([movie("jellyfin:alice", watched_at=NOW - timedelta(hours=1), count=2)], sent=[old, new])
    assert [c.ledger_id for c in result.send] == [4]


def test_excluded_entry_is_never_proposed_but_a_later_rewatch_is_sent():
    old_date = BASELINE - timedelta(days=100)
    excluded = ledger(
        7,
        {"jellyfin": 1, "_excluded": 1, "_view": "jellyfin"},
        BASELINE + timedelta(days=1),
        origin="baseline",
        watched_at=old_date,
    )
    # The backlog never proposes it again.
    backlog = plan([movie("jellyfin:alice", watched_at=old_date)], sent=[excluded], mode="backlog")
    assert backlog.send == []

    # A rewatch after the floor (baseline, or the entry's own date) is sent.
    rewatched = NOW - timedelta(days=2)
    result = plan([movie("jellyfin:alice", watched_at=rewatched, count=2)], sent=[excluded])
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (7, rewatched)
    assert "_excluded" not in cand.counts
    # The excluded row keeps its flag, so the backlog still skips it.
    assert result.count_updates == [(7, {"jellyfin": 2, "_excluded": 1, "_view": "jellyfin"})]

    # Growth dated before the floor is absorbed, flag kept.
    stale = plan([movie("jellyfin:alice", watched_at=old_date, count=3)], sent=[excluded])
    assert stale.send == []
    assert stale.count_updates == [(7, {"jellyfin": 3, "_excluded": 1, "_view": "jellyfin"})]


def test_new_family_with_old_history_does_not_hide_a_real_rewatch():
    # Case E: Plex appears with old history in the same refresh as a Jellyfin rewatch.
    entry = ledger(8, {"jellyfin": 1, "_view": "jellyfin"}, NOW - timedelta(days=30))
    rewatched = NOW - timedelta(hours=3)
    result = plan(
        [
            movie("jellyfin:alice", watched_at=rewatched, count=2),
            movie("plex:alice", watched_at=BASELINE - timedelta(days=100)),
        ],
        sent=[entry],
    )
    [cand] = result.send
    assert (cand.ledger_id, cand.watched_at) == (8, rewatched)
    assert result.count_updates == [(8, {"jellyfin": 2, "plex": 1, "_view": "jellyfin,plex"})]

    # A dated grown family past the floor wins over an undated one.
    result = plan(
        [movie("jellyfin:alice", watched_at=rewatched, count=2), movie("plex:alice", watched_at=None)],
        sent=[entry],
    )
    assert [c.watched_at for c in result.send] == [rewatched]


@pytest.mark.perf
def test_planner_scales_with_a_large_ledger():
    """A guard, not a benchmark: 5,000 episodes against 5,000 ledger rows."""
    facts, sent = [], []
    for s in range(100):
        ids = ExternalIds(tvdb=1000 + s, tmdb=5000 + s)
        for e in range(1, 51):
            facts.append(episode("jellyfin:alice", ep=e, show_ids=ids, watched_at=NOW - timedelta(days=3)))
            sent.append(
                SentEntry(len(sent) + 1, "episode", ids.tokens("show"), 1, e, NOW - timedelta(days=3),
                          {"jellyfin": 1, "_view": "jellyfin"}, "sync", NOW - timedelta(days=2))
            )
    start = time.perf_counter()
    result = plan(facts, rules={("show", "show|tvdb:1000"): True}, sent=sent)
    elapsed = time.perf_counter() - start
    assert result.send == []
    assert elapsed < (5.0 if os.environ.get("CI") else 1.0)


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


@pytest.mark.parametrize(
    ("kind", "defaults", "expected"),
    [
        ("movie", planner.Defaults(movie=True, show=False), True),
        ("movie", planner.Defaults(movie=False, show=True), False),
        ("episode", planner.Defaults(movie=True, show=False), False),
        ("episode", planner.Defaults(movie=False, show=True), True),
    ],
)
def test_send_allowed_without_a_rule_follows_the_account_default(kind, defaults, expected):
    assert planner.send_allowed(kind, frozenset({"x"}), {}, defaults) is expected


def test_send_allowed_explicit_rule_beats_the_default():
    rules = {("show", "x"): False, ("movie", "y"): True}
    send_all = planner.Defaults(movie=True, show=True)
    block_all = planner.Defaults(movie=False, show=False)
    assert planner.send_allowed("episode", frozenset({"x"}), rules, send_all) is False
    assert planner.send_allowed("movie", frozenset({"y"}), rules, block_all) is True


def test_plan_sends_an_unruled_episode_when_the_show_default_is_send():
    from dataclasses import replace

    when = NOW - timedelta(hours=1)
    facts = [episode("jellyfin:alice", show_ids=ExternalIds(tvdb=77), watched_at=when)]
    blocked = plan(facts=facts)
    assert blocked.send == [] and [r for _, r in blocked.skipped] == ["rule"]
    acct = replace(account(), default_show_send=True)
    sent = plan_account(acct, facts, [], SOURCES, {}, [], WINDOW, NOW, "auto")
    assert [c.kind for c in sent.send] == ["episode"]


def test_defaults_for_kind_accepts_only_known_kinds() -> None:
    d = planner.Defaults(movie=True, show=False)
    assert (d.for_kind("movie"), d.for_kind("show"), d.for_kind("episode")) == (True, False, False)
    for bad in ("", "series", "Movie", "bogus"):
        with pytest.raises(ValueError):
            d.for_kind(bad)


def _agree(facts, plays, rules, acct=None):
    """SendTargets says, per watch, exactly what a first auto plan sends."""
    acct = acct or account()
    plan = plan_account(acct, facts, plays, SOURCES, rules, [], WINDOW, NOW, "auto")
    sent = {(c.kind, c.season, c.episode, c.title) for c in plan.send}
    targets = planner.SendTargets(facts, plays, SOURCES)
    out = []
    for f in facts:
        says = targets.receives(acct, rules, f.kind, f.ids, f.season, f.episode)
        assert says == ((f.kind, f.season, f.episode, f.title) in sent), f
        out.append(says)
    return out


def test_send_targets_match_the_plan_on_ids_numbers_and_dates() -> None:
    after = BASELINE + timedelta(days=5)
    facts = [
        movie("jellyfin:alice", "Arrival", watched_at=after),
        movie("jellyfin:alice", "No Ids", ids=ExternalIds(), watched_at=after),
        movie("jellyfin:alice", "Old", ids=ExternalIds(tmdb=2), watched_at=BASELINE - timedelta(days=1)),
        movie("jellyfin:alice", "On Baseline", ids=ExternalIds(tmdb=3), watched_at=BASELINE),
        episode("jellyfin:alice", season=None, ep=None, watched_at=after),
    ]
    assert _agree(facts, [], {}) == [True, False, False, True, False]


def test_send_targets_use_the_oldest_date_of_the_title() -> None:
    facts = [
        movie("jellyfin:alice", watched_at=BASELINE - timedelta(days=1)),
        movie("plex:alice", watched_at=BASELINE + timedelta(days=1)),
    ]
    assert _agree(facts, [], {}) == [False, False]


def test_send_targets_test_episode_rules_on_the_whole_show() -> None:
    after = BASELINE + timedelta(days=5)
    facts = [
        episode("jellyfin:alice", ep=1, show_ids=ExternalIds(tmdb=77), watched_at=after),
        episode("jellyfin:alice", ep=2, show_ids=ExternalIds(tmdb=77, tvdb=88), watched_at=after),
    ]
    acct = TraktAccount(**{**account().__dict__, "default_show_send": True})
    assert _agree(facts, [], {}, acct) == [True, True]
    assert _agree(facts, [], {("show", "show|tvdb:88"): False}, acct) == [False, False]


def test_send_targets_skip_disabled_accounts() -> None:
    facts = [movie("jellyfin:alice", watched_at=BASELINE + timedelta(days=1))]
    acct = TraktAccount(**{**account().__dict__, "enabled": False})
    assert not planner.SendTargets(facts, [], SOURCES).receives(
        acct, {}, "movie", ExternalIds(tmdb=1), None, None
    )


def _follow(plays, rules, sent, acct=None):
    acct = acct or account()
    targets = planner.SendTargets([], plays, SOURCES)
    targets.follow(acct, rules, sent, WINDOW, NOW)
    return lambda when: targets.receives(
        acct, rules, "movie", ExternalIds(tmdb=1), None, None, when
    )


def test_send_targets_follow_the_rewatch_of_a_held_title() -> None:
    """A title held at the baseline is rewatched: the tag is on the watch the plan sends."""
    old, again = BASELINE - timedelta(days=10), NOW - timedelta(hours=1)
    plays = [play("p1", stopped=old), play("p2", stopped=again)]
    held = ledger(5, {"tracearr": 1, "_view": "tracearr"}, NOW - timedelta(days=3),
                  origin="baseline", watched_at=old)
    result = plan_account(account(), [], plays, SOURCES, {}, [held], WINDOW, NOW, "auto")
    assert [(c.ledger_id, c.watched_at) for c in result.send] == [(5, again)]
    says = _follow(plays, {}, [held])
    assert (says(again), says(old)) == (True, False)
    # Without the ledger only the first send is known, and it is held.
    first_only = planner.SendTargets([], plays, SOURCES)
    assert not first_only.receives(account(), {}, "movie", ExternalIds(tmdb=1), None, None, again)

    # Once sent, the plan sends nothing more and the ledger's sync row keeps the tag.
    held_after = ledger(5, {"tracearr": 2, "_view": "tracearr"}, NOW - timedelta(days=3),
                        origin="baseline", watched_at=old)
    sent_row = ledger(6, {"tracearr": 2, "_view": "tracearr"}, NOW, watched_at=again)
    after = plan_account(account(), [], plays, SOURCES, {}, [held_after, sent_row], WINDOW,
                         NOW, "auto")
    assert after.send == []
    says = _follow(plays, {}, [held_after, sent_row])
    assert (says(again), says(old)) == (True, False)

    # A rule that blocks the title wins over both.
    block = {("movie", "movie|tmdb:1"): False}
    assert plan_account(account(), [], plays, SOURCES, block, [held], WINDOW, NOW, "auto").send == []
    assert not _follow(plays, block, [held])(again)
    assert not _follow(plays, block, [held_after, sent_row])(again)


def test_send_targets_skip_a_mirror_the_plan_absorbs() -> None:
    """A rewatch inside the mirror window of the view already counted is not sent, nor tagged."""
    old, again = BASELINE - timedelta(days=10), NOW - timedelta(hours=1)
    plays = [play("p1", stopped=old), play("p2", stopped=again)]
    fresh = ledger(5, {"plex": 1, "_view": "plex"}, NOW - timedelta(hours=2),
                   origin="baseline", watched_at=old)
    assert plan_account(account(), [], plays, SOURCES, {}, [fresh], WINDOW, NOW, "auto").send == []
    assert not _follow(plays, {}, [fresh])(again)


def test_send_targets_skip_a_title_excluded_in_the_backlog_preview() -> None:
    """A backlog exclusion is recorded as an origin="backlog" row but never sent: no tag."""
    old = BASELINE - timedelta(days=10)
    plays = [play("p1", stopped=old)]
    [cand] = plan_account(account(), [], plays, SOURCES, {}, [], WINDOW, NOW, "backlog").send
    assert (cand.ledger_id, cand.watched_at) == (None, old)
    # sync.send_backlog records the excluded title with the EXCLUDED marker, sends nothing.
    excluded = ledger(7, {**cand.counts, planner.EXCLUDED: 1}, NOW - timedelta(hours=1),
                      origin="backlog", watched_at=old)
    assert plan_account(account(), [], plays, SOURCES, {}, [excluded], WINDOW, NOW, "auto").send == []
    assert not _follow(plays, {}, [excluded])(old)
    # A row the backlog really sent keeps its tag.
    sent = ledger(7, dict(cand.counts), NOW - timedelta(hours=1), origin="backlog", watched_at=old)
    assert _follow(plays, {}, [sent])(old)
