import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from divanarr.models import ExternalIds, SourceAccount, WatchFact
from divanarr.trakt.client import Tokens

API = "https://trakt.example.local"
NOW = datetime.now(UTC)
TOKENS = Tokens("access-secret-123", "refresh-secret-456", NOW + timedelta(days=30))
HX = {"HX-Request": "true"}


def _movie(title, tmdb, when):
    return WatchFact(
        account_id="jf-alice", kind="movie", title=title, year=2000, ids=ExternalIds(tmdb=tmdb),
        season=None, episode=None, watched_at=when, play_count=1, runtime_minutes=None,
        rating=None, poster=None, show_title=None,
    )


def _episode(tvdb, season, ep, when):
    return WatchFact(
        account_id="jf-alice", kind="episode", title=f"Ep {ep}", year=None,
        ids=ExternalIds(tvdb=tvdb), season=season, episode=ep, watched_at=when, play_count=1,
        runtime_minutes=None, rating=None, poster=None, show_title="Some Show",
    )


def _seed(client: TestClient) -> None:
    state = client.app.state
    state.repo.upsert_accounts(
        [SourceAccount("jf-alice", "jellyfin", "alice", "jellyfin", True)], seen_at=NOW
    )
    old = NOW - timedelta(days=100)
    state.repo.replace_facts(
        "jf-alice",
        [
            _movie("Heat", 949, old),
            _movie("Alien", 348, old + timedelta(days=1)),
            _movie("Brazil", 68, old + timedelta(days=2)),
            _episode(5, 1, 2, old + timedelta(days=3)),
        ],
    )
    state.people.sync_new_accounts()


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def _pending(client: TestClient, name: str = "carol") -> int:
    store = client.app.state.trakt_store
    acc = store.add_account(name, TOKENS, baseline_at=NOW)
    store.set_backlog_state(acc, "pending")
    store.set_rule(acc, "show", frozenset({"show|tvdb:5"}), True)  # shows default to block
    return acc


def _mock_trakt_watched(router: respx.MockRouter) -> None:
    router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(200, json=[]))
    router.get(f"{API}/sync/watched/shows").mock(return_value=httpx.Response(200, json=[]))


def _at(client: TestClient, acc: int) -> str:
    return client.app.state.repo.kv_get(f"trakt.backlog.{acc}", {})["at"]


def _items(client: TestClient, acc: int) -> list[dict]:
    return client.app.state.repo.kv_get(f"trakt.backlog.{acc}", {}).get("items", [])


def test_account_page_shows_runs_and_skipped_reasons(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    skipped = [["Zodiac", "rule"], ["Alien", "rule"], ["Mystery", "no_ids"],
               ["<b>Tricky</b>", "before_baseline"]]
    store.record_run(acc, True, 3, 5, json.dumps(skipped), None)
    store.record_run(acc, False, 0, 0, "[]", "auth:401")
    body = tclient.get(f"/trakt/{acc}").text
    assert "carol" in body
    assert re.search(r'<td class="num">3</td>\s*<td class="num">5</td>\s*<td class="num">\s*<details', body)
    assert re.search(r'<span class="tabular-nums">4</span>', body)
    assert "Trakt refused the login: reconnect the account" in body and "auth:401" not in body
    assert "Zodiac" in body and "Alien" in body and "Mystery" in body
    assert "&lt;b&gt;Tricky&lt;/b&gt;" in body and "<b>Tricky</b>" not in body
    # grouped by reason: the two rule skips sit under one heading with their count
    assert re.search(r"Blocked by a rule[^<]*\(2\)", body)
    assert "No ids" in body
    assert "Before the baseline" in body
    assert "access-secret-123" not in body and "refresh-secret-456" not in body
    assert tclient.get("/trakt/999").status_code == 404


def test_account_page_lists_only_the_last_ten_runs(tclient: TestClient) -> None:
    acc = tclient.app.state.trakt_store.add_account("carol", TOKENS, baseline_at=NOW)
    for n in range(12):
        tclient.app.state.trakt_store.record_run(acc, True, n, 0, "[]", None)
    body = tclient.get(f"/trakt/{acc}").text
    assert body.count('data-run="') == 10


def test_account_page_counts_what_it_receives(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.set_rule(acc, "movie", frozenset({"movie|tmdb:68"}), False)
    body = tclient.get(f"/trakt/{acc}").text
    assert f'href="/trakt/titles?a{acc}=send"' in body
    assert "2 titles" in body  # Heat and Alien; Brazil blocked, the show defaults to block
    store.set_rule(acc, "show", frozenset({"show|tvdb:5"}), True)
    assert "3 titles" in tclient.get(f"/trakt/{acc}").text


def test_backlog_section_only_while_pending(tclient: TestClient) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    done = store.add_account("dave", TOKENS, baseline_at=NOW)
    assert "backlog/preview" not in tclient.get(f"/trakt/{done}").text
    acc = _pending(tclient)
    body = tclient.get(f"/trakt/{acc}").text
    assert f'hx-post="/trakt/{acc}/backlog/preview"' in body
    assert f'action="/trakt/{acc}/backlog/preview"' in body


def test_backlog_preview_then_send_with_exclusions(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(
        return_value=httpx.Response(200, json={"added": {"movies": 2, "episodes": 0},
                                               "not_found": {}})
    )
    resp = tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    assert resp.status_code == 200 and "<html" not in resp.text
    items = _items(tclient, acc)
    assert [i["title"] for i in items] == ["Heat", "Alien", "Brazil", "Some Show S01E02"]
    stored = tclient.app.state.repo.kv_get(f"trakt.backlog.{acc}", {})
    assert set(stored) == {"at", "items"} and stored["at"]
    assert set(items[0]) == {"key", "title", "kind", "watched_at"}
    assert items[0]["key"] == sorted(items[0]["key"]) and items[0]["kind"] == "movie"
    assert any(k.startswith("s1e2") for k in items[3]["key"])
    # one checkbox per title, all checked, the value is the item index
    boxes = re.findall(r'<input type="checkbox" name="keep" value="(\d+)" checked', resp.text)
    assert boxes == ["0", "1", "2", "3"]
    assert "Heat" in resp.text and "Send 4 titles" in resp.text
    assert "hx-confirm" in resp.text and f'action="/trakt/{acc}/backlog/send"' in resp.text

    # keep Heat and Alien, uncheck Brazil and the episode
    sent = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["0", "1"], "at": _at(tclient, acc)}, headers=HX)
    assert sent.status_code == 200 and sent.headers["HX-Refresh"] == "true"
    body = json.loads(post.calls[0].request.content)
    assert sorted(m["ids"]["tmdb"] for m in body["movies"]) == [348, 949]
    assert "shows" not in body
    assert tclient.app.state.repo.kv_get(f"trakt.backlog.{acc}", None) is None
    assert store.get_account(acc).backlog_state == "done"
    ledger = {frozenset(e.tokens): e for e in store.sent_for(acc)}
    assert len(ledger) == 4  # the excluded ones are remembered, never proposed again
    assert "backlog/preview" not in tclient.get(f"/trakt/{acc}").text


def test_backlog_send_without_javascript_redirects(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    router.post(f"{API}/sync/history").mock(
        return_value=httpx.Response(200, json={"added": {}, "not_found": {}})
    )
    plain = tclient.post(f"/trakt/{acc}/backlog/preview")
    assert plain.status_code == 303 and plain.headers["location"] == f"/trakt/{acc}"
    assert "Send 4 titles" in tclient.get(f"/trakt/{acc}").text
    sent = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["0", "1", "2", "3"], "at": _at(tclient, acc)})
    assert sent.status_code == 303 and sent.headers["location"] == f"/trakt/{acc}"


def test_backlog_send_refuses_stale_preview(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(return_value=httpx.Response(200, json={}))
    tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    repo = tclient.app.state.repo
    stored = repo.kv_get(f"trakt.backlog.{acc}", {})
    stored["at"] = (datetime.now(UTC) - timedelta(hours=1, minutes=1)).isoformat()
    repo.kv_set(f"trakt.backlog.{acc}", stored)
    resp = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["0"], "at": _at(tclient, acc)}, headers=HX)
    assert resp.status_code == 200 and "HX-Refresh" not in resp.headers
    assert "Prepare the preview again" in resp.text
    assert post.call_count == 0
    assert store.sent_for(acc) == [] and store.get_account(acc).backlog_state == "pending"
    # no preview at all is refused the same way
    repo.kv_delete(f"trakt.backlog.{acc}")
    again = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["0"], "at": "x"}, headers=HX)
    assert "Prepare the preview again" in again.text and post.call_count == 0
    # a stale preview never offers its checkboxes
    assert 'name="keep"' not in again.text


def test_backlog_send_needs_at_least_one_kept_title(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(return_value=httpx.Response(200, json={}))
    tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    resp = tclient.post(f"/trakt/{acc}/backlog/send", data={"at": _at(tclient, acc)}, headers=HX)
    assert "Select at least one title" in resp.text and post.call_count == 0
    assert len(_items(tclient, acc)) == 4  # the preview is still there
    junk = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["99", "x"], "at": _at(tclient, acc)}, headers=HX)
    assert "Select at least one title" in junk.text


def test_backlog_dismiss_excludes_everything(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(return_value=httpx.Response(200, json={}))
    tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    resp = tclient.post(f"/trakt/{acc}/backlog/dismiss", data={"at": _at(tclient, acc)}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert post.call_count == 0
    assert store.get_account(acc).backlog_state == "done"
    assert tclient.app.state.repo.kv_get(f"trakt.backlog.{acc}", None) is None
    assert len(store.sent_for(acc)) == 4


def test_backlog_send_refuses_a_form_from_an_older_preview(
    tclient: TestClient, router: respx.MockRouter
) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(return_value=httpx.Response(200, json={}))
    tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    first_at = _at(tclient, acc)
    store.set_rule(acc, "movie", frozenset({"movie|tmdb:949"}), False)  # the data changes
    tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    assert _at(tclient, acc) != first_at and len(_items(tclient, acc)) == 3
    for action, data in (("send", {"keep": ["0", "1", "2"]}), ("dismiss", {})):
        resp = tclient.post(f"/trakt/{acc}/backlog/{action}", data={**data, "at": first_at},
                            headers=HX)
        wording = "Prepare the preview again" if action == "send" else "Prepare it again"
        assert wording in resp.text and "HX-Refresh" not in resp.headers
    none = tclient.post(f"/trakt/{acc}/backlog/send", data={"keep": ["0"]}, headers=HX)
    assert "Prepare the preview again" in none.text  # a form with no version is refused too
    assert post.call_count == 0 and store.sent_for(acc) == []
    assert len(_items(tclient, acc)) == 3  # the newer preview is untouched
    page = tclient.get(f"/trakt/{acc}").text
    assert f'name="at" value="{_at(tclient, acc)}"' in page


def test_backlog_dismiss_with_a_stale_preview_prepares_a_fresh_one(
    tclient: TestClient, router: respx.MockRouter
) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    movies = router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(200, json=[]))
    router.get(f"{API}/sync/watched/shows").mock(return_value=httpx.Response(200, json=[]))
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    tclient.app.state.repo.kv_set(
        f"trakt.backlog.{acc}",
        {"at": old, "items": [{"key": ["movie|tmdb:1"], "title": "Gone", "kind": "movie",
                               "watched_at": old}]},
    )
    resp = tclient.post(f"/trakt/{acc}/backlog/dismiss", data={"at": old}, headers=HX)
    assert resp.headers["HX-Refresh"] == "true"
    assert movies.call_count == 1  # a fresh preview was prepared
    assert store.get_account(acc).backlog_state == "done" and len(store.sent_for(acc)) == 4


def test_backlog_routes_need_a_pending_backlog(tclient: TestClient) -> None:
    _seed(tclient)
    acc = tclient.app.state.trakt_store.add_account("dave", TOKENS, baseline_at=NOW)  # "none"
    for action in ("preview", "send", "dismiss"):
        hx = tclient.post(f"/trakt/{acc}/backlog/{action}", headers=HX)
        assert hx.status_code == 200 and hx.headers["HX-Refresh"] == "true"  # never a silent 409
        plain = tclient.post(f"/trakt/{acc}/backlog/{action}")
        assert plain.status_code == 303 and plain.headers["location"] == f"/trakt/{acc}"


def test_backlog_dismiss_without_preview_prepares_one_first(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    _mock_trakt_watched(router)
    post = router.post(f"{API}/sync/history").mock(return_value=httpx.Response(200, json={}))
    resp = tclient.post(f"/trakt/{acc}/backlog/dismiss")
    assert resp.status_code == 303
    assert store.get_account(acc).backlog_state == "done" and post.call_count == 0


def test_backlog_preview_error_shows_message_and_writes_nothing(tclient: TestClient, router: respx.MockRouter) -> None:
    _seed(tclient)
    store = tclient.app.state.trakt_store
    acc = _pending(tclient)
    router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(500))
    resp = tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    assert resp.status_code == 200
    assert "Trakt had a problem" in resp.text
    assert "refresh-secret-456" not in resp.text and "access-secret-123" not in resp.text
    assert tclient.app.state.repo.kv_get(f"trakt.backlog.{acc}", None) is None
    assert store.sent_for(acc) == []
    assert f'hx-post="/trakt/{acc}/backlog/preview"' in resp.text  # can retry
    # other kinds read differently
    router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(401))
    auth = tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX)
    assert "rejected the login" in auth.text and "Trakt had a problem" not in auth.text


def test_backlog_routes_404_for_unknown_account_and_unconfigured(
    tclient: TestClient, client: TestClient
) -> None:
    for action in ("preview", "send", "dismiss"):
        assert tclient.post(f"/trakt/999/backlog/{action}").status_code == 404
        assert client.post(f"/trakt/1/backlog/{action}").status_code == 404
    assert client.get("/trakt/1").status_code == 404


def test_backlog_dismiss_with_a_changed_preview_says_so_in_its_own_words(
    tclient: TestClient,
) -> None:
    _seed(tclient)
    acc = _pending(tclient)
    now = datetime.now(UTC).isoformat()
    tclient.app.state.repo.kv_set(f"trakt.backlog.{acc}", {"at": now, "items": []})
    resp = tclient.post(f"/trakt/{acc}/backlog/dismiss", data={"at": "other"}, headers=HX)
    assert resp.status_code == 200
    assert "The preview changed. Prepare it again." in resp.text
    assert "before sending" not in resp.text


def test_backlog_page_reply_is_built_off_the_event_loop(
    tclient: TestClient, router: respx.MockRouter, monkeypatch
) -> None:
    import threading

    from divanarr.web import routes_trakt

    threads: list[str] = []
    original = routes_trakt._titles

    def spy(request):
        threads.append(threading.current_thread().name)
        return original(request)

    monkeypatch.setattr(routes_trakt, "_titles", spy)
    _seed(tclient)
    acc = _pending(tclient)
    router.get(f"{API}/sync/watched/movies").mock(return_value=httpx.Response(500))
    loop_thread: list[str] = []

    async def probe() -> None:
        loop_thread.append(threading.current_thread().name)

    tclient.portal.call(probe)
    resp = tclient.post(f"/trakt/{acc}/backlog/preview")  # no htmx: the whole page
    assert resp.status_code == 200
    assert threads and loop_thread[0] not in threads


def _card(client: TestClient, acc: int) -> str:
    body = client.get("/trakt").text
    start = body.index("carol")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body[start:start + 3000]))


def test_card_shows_the_real_total_with_a_breakdown(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    items = [[f"T{n}", "rule"] for n in range(50)]
    stored = {"total": 1312, "by_reason": {"rule": 1280, "before_baseline": 25, "no_ids": 7},
              "items": items}
    store.record_run(acc, True, 1, 1, json.dumps(stored), None)
    card = _card(tclient, acc)
    assert "1,312 skipped (1,280 by rule, 25 before connecting, 7 without IDs)" in card
    page = tclient.get(f"/trakt/{acc}").text
    assert "T49" in page and "T50" not in page
    assert "1,262 more" in page  # 1312 stored total minus the 50 listed


def test_card_still_reads_the_old_list_format(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    old = [["A", "rule"], ["B", "rule"], ["C", "not_found"]]
    store.record_run(acc, True, 0, 0, json.dumps(old), None)
    assert "3 skipped (2 by rule, 1 not found on Trakt)" in _card(tclient, acc)
    page = tclient.get(f"/trakt/{acc}").text
    assert "more" not in re.sub(r"<[^>]+>", " ", page).split("Blocked by a rule")[-1]


def test_card_without_skips_shows_no_skipped_text(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 1, 0, json.dumps({"total": 0, "by_reason": {}, "items": []}), None)
    assert "skipped" not in _card(tclient, acc)


def test_account_card_numbers_are_mono(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 3, 5, "[]", None)
    body = tclient.get("/trakt").text
    assert re.search(r'<span class="font-mono[^"]*">3 movies', body)
    assert re.search(r'<span class="font-mono[^"]*">Last sync', body)



def test_runs_render_as_data_table(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 3, 7, "[]", None)
    store.record_run(acc, False, 0, 0, "[]", "boom")
    body = tclient.get(f"/trakt/{acc}").text
    table = body[body.index('<table class="data-table'):body.index("</table>")]
    assert table.count('<th scope="col"') == 5
    assert table.count('data-run="') == 2
    assert re.search(r'<td class="num">3</td>\s*<td class="num">7</td>', table)
    assert "boom" in table  # the error sits in the failed run's Result popover


def _run_row(body: str, run_id: int) -> str:
    start = body.index(f'data-run="{run_id}"')
    return body[start:body.index("</tbody>", start)]


def _runs(client: TestClient, acc: int) -> list[int]:
    return [r["id"] for r in client.app.state.trakt_store.last_runs(acc, 10)]


def test_runs_table_has_no_detail_rows(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 1, 0, json.dumps([["Zodiac", "rule"]]), None)
    store.record_run(acc, False, 0, 0, "[]", "auth:401")
    body = tclient.get(f"/trakt/{acc}").text
    assert "data-table-detail" not in body and "run-details" not in body
    for run_id in _runs(tclient, acc):
        assert _run_row(body, run_id).count("<tr") == 1


def test_skipped_popover_lists_grouped_names_and_the_more_count(tclient: TestClient) -> None:
    tclient.cookies.set("lang", "en")
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    stored = {"total": 7, "by_reason": {"rule": 5, "no_ids": 2},
              "items": [["Zodiac", "rule"], ["Alien", "rule"], ["Mystery", "no_ids"]]}
    store.record_run(acc, True, 1, 0, json.dumps(stored), None)
    row = _run_row(tclient.get(f"/trakt/{acc}").text, _runs(tclient, acc)[0])
    cells = re.findall(r"<td[^>]*>.*?</td>", row, re.S)
    skipped = cells[-1]
    assert '<details class="cell-popover"' in skipped
    summary = re.search(r"<summary[^>]*>(.*?)</summary>", skipped, re.S).group(1)
    assert re.sub(r"<[^>]+>", " ", summary).split()[-1] == "7"
    assert "Skipped titles" in summary  # sr-only name for the disclosure
    panel = skipped.split("</summary>", 1)[1]
    assert re.search(r"Blocked by a rule[^<]*\(2\)", panel)
    assert panel.index("Zodiac") < panel.index("Alien") < panel.index("No ids") < panel.index("Mystery")
    assert "4 more not listed" in panel
    assert 'class="cell-popover-panel' in panel


def test_zero_skipped_is_plain_text(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 1, 0, "[]", None)
    row = _run_row(tclient.get(f"/trakt/{acc}").text, _runs(tclient, acc)[0])
    assert "<details" not in row
    assert re.search(r'<td class="num text-muted">0</td>', row)


def test_failed_run_shows_the_error_message_in_a_popover(tclient: TestClient) -> None:
    tclient.cookies.set("lang", "en")
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, False, 0, 0, "[]", "http:502 <bad gateway>")
    row = _run_row(tclient.get(f"/trakt/{acc}").text, _runs(tclient, acc)[0])
    result = re.findall(r"<td[^>]*>.*?</td>", row, re.S)[0]
    assert '<details class="cell-popover"' in result
    summary = re.search(r"<summary[^>]*>(.*?)</summary>", result, re.S).group(1)
    assert "Error" in summary
    assert re.search(r'<summary[^>]*title="http:502 &lt;bad gateway&gt;"', result)
    assert '<span class="sr-only">http:502 &lt;bad gateway&gt;</span>' in summary
    panel = result.split("</summary>", 1)[1]
    assert "http:502 &lt;bad gateway&gt;" in panel and "<bad gateway>" not in row


def test_ok_run_result_is_not_a_popover(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 1, 0, "[]", None)
    row = _run_row(tclient.get(f"/trakt/{acc}").text, _runs(tclient, acc)[0])
    assert "<details" not in row


def test_run_popovers_carry_no_inline_style_or_handlers(tclient: TestClient) -> None:
    store = tclient.app.state.trakt_store
    acc = store.add_account("carol", TOKENS, baseline_at=NOW)
    store.record_run(acc, True, 1, 0, json.dumps([["Zodiac", "rule"]]), None)
    store.record_run(acc, False, 0, 0, "[]", "auth:401")
    body = tclient.get(f"/trakt/{acc}").text
    assert "style=" not in body
    assert not re.search(r"\son[a-z]+=", body)


def _waiting_for_reconnect(client: TestClient) -> int:
    acc = _pending(client)
    client.app.state.trakt_store.clear_all_tokens()
    return acc


def test_backlog_panel_points_to_reconnect_while_tokens_are_missing(tclient: TestClient) -> None:
    _seed(tclient)
    acc = _waiting_for_reconnect(tclient)
    page = tclient.get(f"/trakt/{acc}").text
    assert 'id="backlog"' in page
    assert "Reconnect this account first" in page
    assert f"/trakt/{acc}/backlog/preview" not in page
    assert f"/trakt/{acc}/backlog/dismiss" not in page
    assert 'hx-post="/trakt/connect"' in page


@pytest.mark.parametrize("action", ["preview", "dismiss", "send"])
def test_backlog_actions_refuse_while_tokens_are_missing(
    tclient: TestClient, router: respx.MockRouter, action: str
) -> None:
    _seed(tclient)
    acc = _waiting_for_reconnect(tclient)
    trakt = router.route(host="trakt.example.local")
    resp = tclient.post(f"/trakt/{acc}/backlog/{action}", headers=HX, data={"at": ""})
    assert resp.status_code == 200
    assert "Reconnect this account first" in resp.text
    assert "Remove the account" not in resp.text
    assert trakt.call_count == 0
    store = tclient.app.state.trakt_store
    assert store.get_account(acc).backlog_state == "pending"
    assert store.last_runs(acc) == []


def test_auth_error_never_suggests_removing_the_account(tclient: TestClient) -> None:
    from divanarr import i18n

    for lang in ("en", "it"):
        text = i18n.t(lang, "trakt.backlog.error.auth")
        assert "Remove" not in text and "Rimuovi" not in text


def test_sync_now_for_an_account_waiting_for_reconnect_explains(tclient: TestClient, router) -> None:
    _seed(tclient)
    acc = _waiting_for_reconnect(tclient)
    trakt = router.route(host="trakt.example.local")
    resp = tclient.post(f"/trakt/{acc}/sync")
    assert resp.status_code == 303 and resp.headers["location"] == f"/trakt/{acc}"
    assert "Reconnect needed" in tclient.get(f"/trakt/{acc}").text
    assert trakt.call_count == 0
    htmx = tclient.post(f"/trakt/{acc}/sync", headers=HX)
    assert htmx.headers.get("HX-Redirect") == f"/trakt/{acc}"


def test_card_swaps_sync_for_details_while_tokens_are_missing(tclient: TestClient) -> None:
    _seed(tclient)
    acc = _waiting_for_reconnect(tclient)
    body = tclient.get("/trakt").text
    card = body[body.index(f'href="/trakt/{acc}"'):]
    assert f'action="/trakt/{acc}/sync"' not in card
    # One Reconnect button per view: the notice's. The action slot links to the account page.
    assert card.count('hx-post="/trakt/connect"') == 1
    assert card.count('aria-label="Reconnect carol to Trakt"') == 1
    assert 'aria-label="Open the account page of carol"' in card
    assert 'title="Details"' in card


def test_account_page_has_one_reconnect_button(tclient: TestClient) -> None:
    _seed(tclient)
    acc = _waiting_for_reconnect(tclient)
    page = tclient.get(f"/trakt/{acc}").text
    assert page.count('hx-post="/trakt/connect"') == 1
    assert "Reconnect this account first" in page
    panel = tclient.post(f"/trakt/{acc}/backlog/preview", headers=HX).text
    assert "Reconnect this account first" in panel
    assert 'hx-post="/trakt/connect"' not in panel


def test_run_errors_render_as_friendly_text(tclient: TestClient) -> None:
    _seed(tclient)
    acc = _pending(tclient)
    store = tclient.app.state.trakt_store
    store.record_run(acc, False, 0, 0, "[]", "auth:401")
    page = tclient.get(f"/trakt/{acc}").text
    assert "Trakt refused the login: reconnect the account" in page
    assert "auth:401" not in page
    card = tclient.get("/trakt").text
    assert "Trakt refused the login: reconnect the account" in card and "auth:401" not in card
    tclient.cookies.set("lang", "it")
    assert "Trakt ha rifiutato l&#39;accesso" in tclient.get(f"/trakt/{acc}").text
