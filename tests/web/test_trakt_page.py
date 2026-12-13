import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import respx
from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens

API = "https://trakt.example.local"
ACCESS = "access-secret-123"
REFRESH = "refresh-secret-456"
NOW = datetime.now(UTC)
TOKENS = Tokens(ACCESS, REFRESH, NOW + timedelta(days=30))
HX = {"HX-Request": "true"}


def _seed_people(client: TestClient) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    state.repo.replace_facts(
        "jf-alice",
        [
            WatchFact(
                account_id="jf-alice", kind="movie", title="The Matrix", year=1999,
                ids=ExternalIds(tmdb=603), season=None, episode=None,
                watched_at=NOW - timedelta(hours=3), play_count=1, runtime_minutes=100,
                rating=None, poster=None, show_title=None,
            ),
            WatchFact(
                account_id="jf-alice", kind="episode", title="Pilot", year=None,
                ids=ExternalIds(tvdb=5), season=1, episode=2,
                watched_at=NOW - timedelta(days=2), play_count=1, runtime_minutes=40,
                rating=None, poster=None, show_title="Some Show",
            ),
        ],
    )
    state.people.sync_new_accounts()


def _account(client: TestClient, name: str = "carol") -> int:
    return client.app.state.trakt_store.add_account(name, TOKENS, baseline_at=NOW)


def test_trakt_page_unconfigured_empty_state(client: TestClient) -> None:
    client.cookies.set("lang", "en")
    body = client.get("/trakt").text
    assert "TRAKT_CLIENT_ID" in body and "TRAKT_CLIENT_SECRET" in body
    assert "/trakt/connect" not in body
    for path in ("/trakt/connect", "/trakt/connect/poll", "/trakt/sync", "/trakt/people",
                 "/trakt/1/enabled", "/trakt/1/sync", "/trakt/1/delete"):
        assert client.post(path, follow_redirects=False).status_code == 404


def test_trakt_page_lists_accounts_with_last_run(tclient: TestClient) -> None:
    _seed_people(tclient)
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    store.record_run(acc, True, 3, 5, "[]", None)
    bad = _account(tclient, "dave")
    store.record_run(bad, False, 0, 0, "[]", "auth:401")
    body = tclient.get("/trakt").text
    assert "carol" in body and "dave" in body
    assert "3 movies" in body and "5 episodes" in body
    assert "Trakt refused the login: reconnect the account" in body and "auth:401" not in body
    assert f'action="/trakt/{acc}/sync"' in body
    assert f'href="/trakt/{acc}"' in body
    assert 'action="/trakt/sync"' in body
    assert 'action="/trakt/people"' in body
    assert "The Matrix" in body and "alice" in body
    assert "S01E02" in body and "Some Show" in body


def test_nav_has_four_items_and_trakt_current(tclient: TestClient) -> None:
    body = tclient.get("/trakt").text
    for href in ("/all", "/history", "/trakt", "/settings"):
        assert f'href="{href}"' in body
    assert body.count('class="bottom-item"') == 4
    assert 'href="/trakt" class="bottom-item" aria-current="page"' in body
    assert "grid-cols-4" in body


@respx.mock
def test_connect_returns_user_code_partial(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/code").mock(
        return_value=httpx.Response(
            200,
            json={
                "device_code": "dev-123", "user_code": "ABCD1234",
                "verification_url": "https://trakt.example.local/activate",
                "expires_in": 600, "interval": 5,
            },
        )
    )
    resp = tclient.post("/trakt/connect", headers=HX)
    assert resp.status_code == 200
    assert "ABCD1234" in resp.text
    assert 'href="https://trakt.example.local/activate"' in resp.text
    assert 'name="device_code" value="dev-123"' in resp.text
    assert 'hx-post="/trakt/connect/poll"' in resp.text
    assert "every 5s" in resp.text


@respx.mock
def test_connect_failure_shows_retry(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/code").mock(return_value=httpx.Response(500))
    resp = tclient.post("/trakt/connect", headers=HX)
    assert resp.status_code == 200
    assert 'hx-post="/trakt/connect"' in resp.text


@respx.mock
def test_poll_approved_adds_account_with_pending_backlog(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 7200,
                  "created_at": int(NOW.timestamp())},
        )
    )
    respx.get(f"{API}/users/settings").mock(
        return_value=httpx.Response(200, json={"user": {"username": "erin"}})
    )
    resp = tclient.post("/trakt/connect/poll", data={"device_code": "dev-123"}, headers=HX)
    assert resp.status_code == 200
    assert resp.headers["HX-Refresh"] == "true"
    accounts = tclient.app.state.trakt_store.list_accounts()
    assert [a.username for a in accounts] == ["erin"]
    assert accounts[0].backlog_state == "pending"
    assert ACCESS not in resp.text and REFRESH not in resp.text


@respx.mock
def test_poll_reconnect_keeps_finished_backlog(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient, "erin")
    store.set_backlog_state(acc, "done")
    respx.post(f"{API}/oauth/device/token").mock(
        return_value=httpx.Response(
            200, json={"access_token": "n", "refresh_token": "r", "expires_in": 7200}
        )
    )
    respx.get(f"{API}/users/settings").mock(
        return_value=httpx.Response(200, json={"user": {"username": "erin"}})
    )
    tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert store.get_account(acc).backlog_state == "done"


@respx.mock
def test_poll_pending_and_denied(tclient: TestClient) -> None:
    route = respx.post(f"{API}/oauth/device/token")
    route.mock(return_value=httpx.Response(400))
    pending = tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert pending.status_code == 200
    assert "HX-Refresh" not in pending.headers
    assert 'hx-post="/trakt/connect/poll"' in pending.text
    route.mock(return_value=httpx.Response(418))
    denied = tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    assert 'hx-post="/trakt/connect"' in denied.text
    assert 'hx-post="/trakt/connect/poll"' not in denied.text
    assert tclient.app.state.trakt_store.list_accounts() == []


def test_enable_toggle(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    resp = tclient.post(f"/trakt/{acc}/enabled", data={"enabled": "0"})
    assert resp.status_code == 303 and resp.headers["location"] == "/trakt"
    assert store.get_account(acc).enabled is False
    resp = tclient.post(f"/trakt/{acc}/enabled", data={"enabled": "1"}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert store.get_account(acc).enabled is True
    assert tclient.post("/trakt/999/enabled", data={"enabled": "1"}).status_code == 404


@respx.mock
def test_sync_now_and_sync_all_record_runs(tclient: TestClient) -> None:
    _seed_people(tclient)
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    _account(tclient, "dave")
    respx.post(f"{API}/sync/history").mock(
        return_value=httpx.Response(200, json={"added": {"movies": 0, "episodes": 0}, "not_found": {}})
    )
    resp = tclient.post(f"/trakt/{acc}/sync", headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert len(store.last_runs(acc)) == 1
    resp = tclient.post("/trakt/sync")
    assert resp.status_code == 303
    assert len(store.last_runs(acc)) == 2
    assert tclient.post("/trakt/999/sync").status_code == 404


def test_delete_account(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = _account(tclient)
    page = tclient.get("/trakt").text
    assert f'action="/trakt/{acc}/delete"' in page
    assert "data-confirm" in page
    assert tclient.post(f"/trakt/{acc}/delete").status_code == 303
    assert store.get_account(acc) is None
    assert tclient.post(f"/trakt/{acc}/delete").status_code == 404


def test_source_people_saved(tclient: TestClient) -> None:
    _seed_people(tclient)
    state = tclient.app.state
    pid = state.people.list()[0].id
    resp = tclient.post("/trakt/people", data={"person_id": [str(pid)]})
    assert resp.status_code == 303 and resp.headers["location"] == "/trakt"
    assert state.trakt_store.source_people() == [pid]
    resp = tclient.post("/trakt/people", data={"person_id": [str(pid)]}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"


def test_no_token_in_html(tclient: TestClient) -> None:
    _seed_people(tclient)
    _account(tclient)
    body = tclient.get("/trakt").text
    assert ACCESS not in body and REFRESH not in body


def _terminal(resp) -> None:
    """An end state replaces the whole device card, not just the poll form."""
    assert resp.status_code == 200
    assert resp.headers["HX-Retarget"] == "#device-flow"
    assert resp.headers["HX-Reswap"] == "outerHTML"
    assert 'hx-post="/trakt/connect"' in resp.text
    assert 'hx-post="/trakt/connect/poll"' not in resp.text


@respx.mock
def test_connect_carries_the_device_deadline(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/code").mock(
        return_value=httpx.Response(
            200,
            json={"device_code": "dev-123", "user_code": "ABCD1234",
                  "verification_url": "https://trakt.example.local/activate",
                  "expires_in": 600, "interval": 5},
        )
    )
    before = int(datetime.now(UTC).timestamp())
    resp = tclient.post("/trakt/connect", headers=HX)
    deadline = int(re.search(r'name="deadline" value="(\d+)"', resp.text).group(1))
    assert before + 600 <= deadline <= before + 602


@respx.mock
def test_poll_after_the_deadline_is_expired_without_asking_trakt(tclient: TestClient) -> None:
    route = respx.post(f"{API}/oauth/device/token").mock(return_value=httpx.Response(400))
    past = int(datetime.now(UTC).timestamp()) - 1
    resp = tclient.post(
        "/trakt/connect/poll", data={"device_code": "x", "deadline": str(past)}, headers=HX
    )
    _terminal(resp)
    assert "expired" in resp.text
    assert route.call_count == 0
    live = tclient.post(
        "/trakt/connect/poll",
        data={"device_code": "x", "deadline": str(past + 3600)}, headers=HX,
    )
    assert route.call_count == 1 and 'hx-post="/trakt/connect/poll"' in live.text
    assert f'name="deadline" value="{past + 3600}"' in live.text  # carried to the next poll


@respx.mock
def test_poll_expired_denied_and_failed_replace_the_card(tclient: TestClient) -> None:
    route = respx.post(f"{API}/oauth/device/token")
    for status in (410, 418, 500):
        route.mock(return_value=httpx.Response(status))
        _terminal(tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX))
    route.mock(return_value=httpx.Response(410))
    assert "expired" in tclient.post(
        "/trakt/connect/poll", data={"device_code": "x"}, headers=HX
    ).text


@respx.mock
def test_poll_slow_down_adds_five_seconds(tclient: TestClient) -> None:
    respx.post(f"{API}/oauth/device/token").mock(return_value=httpx.Response(429))
    resp = tclient.post(
        "/trakt/connect/poll", data={"device_code": "x", "interval": "5"}, headers=HX
    )
    assert resp.status_code == 200
    assert "HX-Retarget" not in resp.headers and "HX-Reswap" not in resp.headers
    assert 'hx-trigger="every 10s"' in resp.text
    assert 'name="interval" value="10"' in resp.text
    assert "role=\"status\"" not in resp.text  # the container already has aria-live


def test_poll_unexpected_error_is_a_failed_end_state_and_logs_no_secret(
    tclient: TestClient, monkeypatch, caplog
) -> None:
    async def boom(_code: str):
        raise RuntimeError("device-code-secret-789")

    monkeypatch.setattr(tclient.app.state.trakt_client, "poll_device", boom)
    with caplog.at_level("DEBUG"):
        resp = tclient.post("/trakt/connect/poll", data={"device_code": "x"}, headers=HX)
    _terminal(resp)
    assert "Could not reach Trakt" in resp.text
    assert "device-code-secret-789" not in caplog.text + resp.text
    assert "RuntimeError" in caplog.text


def test_sync_button_label_contains_its_visible_text(tclient: TestClient) -> None:
    _account(tclient)
    body = tclient.get("/trakt").text
    assert 'aria-label="Sync now, carol"' in body
    tclient.cookies.set("lang", "it")
    assert 'aria-label="Sincronizza ora, carol"' in tclient.get("/trakt").text


def test_people_sheet_on_trakt_shows_its_own_title_and_hint(tclient: TestClient) -> None:
    _seed_people(tclient)
    body = tclient.get("/trakt").text
    assert 'id="people-sheet"' in body
    assert "Whose watches go to Trakt?" in body
    assert "Only what the selected people watched is sent." in body
    assert "Who has to have watched it?" not in body  # not the /all copy


def test_trakt_empty_state_uses_illustration(client: TestClient, tclient: TestClient) -> None:
    client.cookies.set("lang", "en")
    assert 'data-illustration="tv"' in client.get("/trakt").text  # not configured
    tclient.cookies.set("lang", "en")
    assert 'data-illustration="tv"' in tclient.get("/trakt").text  # configured, no accounts


def test_recent_empty_state_uses_tv_illustration(tclient: TestClient) -> None:
    body = tclient.get("/trakt").text
    recent = body.split('id="recent-title"', 1)[1]
    assert 'data-illustration="tv"' in recent.split("</section>", 1)[0]
    assert "empty-icon" not in body


def test_trakt_actions_share_one_row_connect_then_titles_then_sync(tclient: TestClient) -> None:
    _account(tclient)
    body = tclient.get("/trakt").text
    connect = body.index('action="/trakt/connect"')
    sync = body.index('action="/trakt/sync"')
    titles = body.index('href="/trakt/titles"')
    flow = body.index('id="device-flow"')
    assert connect < titles < sync < flow


def test_account_card_has_settings_button_next_to_sync_and_delete(tclient: TestClient) -> None:
    account_id = _account(tclient)
    body = tclient.get("/trakt").text
    card = body[body.index(f'action="/trakt/{account_id}/sync"') - 600:body.index(f'action="/trakt/{account_id}/delete"')]
    assert f'href="/trakt/{account_id}" class="card-action"' in card
    assert "Settings" in card or "Impostazioni" in card



def test_account_card_action_styles_exist() -> None:
    from pathlib import Path

    css = (Path(__file__).resolve().parents[2] / "divanarr" / "web" / "static" / "css" / "input.css").read_text()
    assert ".card-actions {" in css and ".card-action {" in css



def test_account_card_actions_are_icons_with_hidden_labels_in_header(tclient: TestClient) -> None:
    account_id = _account(tclient)
    body = tclient.get("/trakt").text
    header = body[body.index(f'href="/trakt/{account_id}"'):body.index(f'action="/trakt/{account_id}/enabled"')]
    assert header.count('class="card-action-label"') == 3
    for path in (f'href="/trakt/{account_id}" class="card-action"', f'action="/trakt/{account_id}/sync"',
                 f'action="/trakt/{account_id}/delete"'):
        assert path in header


def test_account_pause_is_a_card_action_not_a_switch_track(tclient: TestClient) -> None:
    account_id = _account(tclient)
    card = tclient.get("/trakt").text.split('<li class="card">', 1)[1].split("</li>", 1)[0]
    actions = card[card.index('class="card-actions"'):]
    assert f'action="/trakt/{account_id}/enabled"' in actions
    assert 'class="card-action card-toggle" role="switch" aria-checked="true"' in actions
    assert "switch-track" not in card
    assert "Active" in actions or "Attivo" in actions
    tclient.post(f"/trakt/{account_id}/enabled", data={"enabled": "0"})
    card = tclient.get("/trakt").text.split('<li class="card">', 1)[1].split("</li>", 1)[0]
    assert 'aria-checked="false"' in card and ("Paused" in card or "In pausa" in card)


def _recent_item(body: str, title: str) -> str:
    section = body.split('id="recent-title"', 1)[1].split("</section>", 1)[0]
    return next(li for li in section.split("<li>")[1:] if title in li)


def test_recent_watch_lists_exactly_the_receiving_accounts(tclient: TestClient) -> None:
    tclient.cookies.set("lang", "en")
    _seed_people(tclient)  # The Matrix 3 hours ago, Some Show S01E02 2 days ago
    store = tclient.app.state.trakt_store
    old = NOW - timedelta(days=10)
    late = store.add_account("carol", TOKENS, baseline_at=NOW - timedelta(days=1))
    blocker = store.add_account("dave", TOKENS, baseline_at=old)
    store.set_rule(blocker, "movie", frozenset({"movie|tmdb:603"}), False)
    store.set_default(blocker, "show", True, [])
    off = store.add_account("erin", TOKENS, baseline_at=old)
    store.set_enabled(off, False)
    store.add_account("frank", TOKENS, baseline_at=old)
    body = tclient.get("/trakt").text
    tags = r'data-trakt-account="([^"]+)"'
    # carol's baseline is after the episode; dave blocks the movie by rule and sends shows
    # by default; erin is disabled; frank keeps the initial defaults (movies only).
    assert re.findall(tags, _recent_item(body, "The Matrix")) == ["carol", "frank"]
    assert re.findall(tags, _recent_item(body, "Some Show")) == ["dave"]
    matrix = _recent_item(body, "The Matrix")
    assert '<span class="sr-only">Sent to Trakt:</span>' in matrix
    assert matrix.index('class="source-badge"') < matrix.index("data-trakt-account")


def test_recent_watch_without_receivers_shows_no_tags(tclient: TestClient) -> None:
    _seed_people(tclient)
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)  # after every watch
    store.set_default(acc, "show", True, [])
    body = tclient.get("/trakt").text
    assert "data-trakt-account" not in body
    assert "trakt-tag" not in body


def _fact(kind, title, ids, when, season=None, episode=None, show=None):
    return WatchFact(
        account_id="jf-alice", kind=kind, title=title, year=2001 if kind == "movie" else None,
        ids=ids, season=season, episode=episode, watched_at=when, play_count=1,
        runtime_minutes=None, rating=None, poster=None, show_title=show,
    )


def _seed_facts(client: TestClient, facts: list[WatchFact]) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    state.repo.replace_facts("jf-alice", facts)
    state.people.sync_new_accounts()


def test_recent_watch_the_planner_never_plans_gets_no_tag(tclient: TestClient) -> None:
    when = NOW - timedelta(hours=2)
    _seed_facts(tclient, [
        _fact("movie", "Nameless Reel", ExternalIds(), when),
        _fact("episode", "Special", ExternalIds(tvdb=9), when, show="Odd Show"),
        _fact("movie", "Heat", ExternalIds(tmdb=949), when),
    ])
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW - timedelta(days=1))
    store.set_default(acc, "show", True, [])
    body = tclient.get("/trakt").text
    tags = r'data-trakt-account="([^"]+)"'
    assert re.findall(tags, _recent_item(body, "Nameless Reel")) == []  # no ids: never sent
    assert re.findall(tags, _recent_item(body, "Odd Show")) == []  # no episode number
    assert re.findall(tags, _recent_item(body, "Heat")) == ["carol"]


def test_recent_episode_rule_is_tested_on_the_whole_show(tclient: TestClient) -> None:
    when = NOW - timedelta(hours=2)
    _seed_facts(tclient, [
        _fact("episode", "One", ExternalIds(tmdb=77), when, season=1, episode=1, show="Linked"),
        _fact("episode", "Two", ExternalIds(tmdb=77, tvdb=88), when - timedelta(hours=1),
              season=1, episode=2, show="Linked"),
    ])
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW - timedelta(days=1))
    store.set_default(acc, "show", True, [])
    store.set_rule(acc, "show", frozenset({"show|tvdb:88"}), False)
    body = tclient.get("/trakt").text
    assert "data-trakt-account" not in body  # S01E01 carries only tmdb, but the show is blocked


def test_recent_watch_on_the_baseline_counts_as_sent(tclient: TestClient) -> None:
    when = NOW - timedelta(hours=2)
    _seed_facts(tclient, [_fact("movie", "Heat", ExternalIds(tmdb=949), when)])
    tclient.app.state.trakt_store.add_account("carol", TOKENS, baseline_at=when)
    body = tclient.get("/trakt").text
    assert re.findall(r'data-trakt-account="([^"]+)"', _recent_item(body, "Heat")) == ["carol"]


def test_recent_rewatch_of_a_title_held_at_the_baseline_is_tagged(tclient: TestClient) -> None:
    from divanarr.trakt.store import SentEntry

    old, again = NOW - timedelta(days=20), NOW - timedelta(hours=2)
    state = tclient.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True),
         SourceAccount("px-alice", "plex", "alice", "plex", True)],
        seen_at=NOW,
    )
    heat = _fact("movie", "Heat", ExternalIds(tmdb=949), old)
    state.repo.replace_facts("px-alice", [replace(heat, account_id="px-alice")])
    state.repo.replace_facts("jf-alice", [replace(heat, watched_at=again)])
    state.people.sync_new_accounts()
    store = state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW - timedelta(days=5))
    # The first sync held the Plex watch, from before the baseline, as a baseline row.
    store.record_sent(acc, [SentEntry(
        id=None, kind="movie", tokens=frozenset({"movie|tmdb:949"}), season=None, episode=None,
        watched_at=old, counts={"plex": 1, "_view": "plex"}, origin="baseline",
        sent_at=NOW - timedelta(days=3),
    )])
    body = tclient.get("/trakt").text
    # The Jellyfin rewatch is what the next sync sends.
    assert re.findall(r'data-trakt-account="([^"]+)"', _recent_item(body, "Heat")) == ["carol"]
