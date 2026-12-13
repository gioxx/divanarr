"""Stored source errors: stable codes, translated when shown; old free text still shows."""

import json
import sqlite3
from pathlib import Path

import pytest

from divanarr import db as db_module
from divanarr.run_errors import describe


@pytest.mark.parametrize(
    "raw, en, it",
    [
        ("code:unreachable", "unreachable", "non raggiungibile"),
        ("code:timeout", "timed out", "tempo scaduto"),
        ("code:http:401", "HTTP 401 response", "risposta HTTP 401"),
        ("code:network", "network error", "errore di rete"),
        ("code:hidden", "failed (details in the server log)", "non riuscito (dettagli nel log del server)"),
        ("unknown Plex account x", "unknown Plex account x", "unknown Plex account x"),
        ("", "", ""),
        (None, "", ""),
        ("code:http:abc", "failed (details in the server log)", "non riuscito (dettagli nel log del server)"),
        ("code:bogus", "failed (details in the server log)", "non riuscito (dettagli nel log del server)"),
    ],
)
def test_describe_translates_codes_and_keeps_free_text(raw, en, it) -> None:
    assert describe("en", raw) == en
    assert describe("it", raw) == it


def test_run_error_keys_exist_in_both_languages() -> None:
    root = Path(__file__).parent.parent / "divanarr" / "locales"
    en = {k for k in json.loads((root / "en.json").read_text()) if k.startswith("run.error.")}
    it = {k for k in json.loads((root / "it.json").read_text()) if k.startswith("run.error.")}
    assert en == it and len(en) == 5


def _old_db(tmp_path: Path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "old.db")
    for n, script in enumerate(db_module._MIGRATIONS[:version], start=1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    conn.executemany(
        "INSERT INTO refresh_runs (source, started_at, finished_at, ok, error, facts) "
        "VALUES (?, 't', 't', ?, ?, 0)",
        [
            ("plex", 0, "All connection attempts failed for http://192.0.2.5:32400/x"),
            ("jellyfin", 0, "unknown Jellyfin account 7"),
            ("tracearr", 1, None),
        ],
    )
    conn.commit()
    return conn


def test_migration_hides_old_errors_with_urls(tmp_path: Path) -> None:
    conn = _old_db(tmp_path, db_module.SCHEMA_VERSION - 1)
    db_module.migrate(conn)
    rows = dict(conn.execute("SELECT source, error FROM refresh_runs").fetchall())
    assert rows == {"plex": "code:hidden", "jellyfin": "unknown Jellyfin account 7", "tracearr": None}
    conn.close()


@pytest.mark.parametrize(
    "raw, en, it",
    [
        ("ConnectError", "unreachable", "non raggiungibile"),
        ("timeout", "timed out", "tempo scaduto"),
        ("ReadTimeout", "timed out", "tempo scaduto"),
        ("RemoteProtocolError", "network error", "errore di rete"),
        ("HTTP 502", "HTTP 502 response", "risposta HTTP 502"),
    ],
)
def test_describe_maps_the_previous_dev_format(raw, en, it) -> None:
    assert describe("en", raw) == en
    assert describe("it", raw) == it


@pytest.mark.parametrize(
    "raw, en, it",
    [
        ("auth:401", "Trakt refused the login: reconnect the account",
         "Trakt ha rifiutato l'accesso: ricollega l'account"),
        ("auth:None", "Trakt refused the login: reconnect the account",
         "Trakt ha rifiutato l'accesso: ricollega l'account"),
        ("network:None", "Trakt unreachable", "Trakt non raggiungibile"),
        ("rate:429", "Trakt is limiting requests: it will be retried",
         "Trakt sta limitando le richieste: si riproverà"),
        ("server:502", "Trakt HTTP 502 response", "risposta HTTP 502 da Trakt"),
        ("bad_request:422", "Trakt HTTP 422 response", "risposta HTTP 422 da Trakt"),
        ("internal:None", "unexpected error (details in the server log)",
         "errore imprevisto (dettagli nel log del server)"),
        ("reconnect", "waiting for reconnect", "in attesa di essere ricollegato"),
        ("something:else", "something:else", "something:else"),
        ("server:None", "server:None", "server:None"),
        (None, "", ""),
    ],
)
def test_describe_trakt_translates_sync_errors(raw, en, it) -> None:
    from divanarr.run_errors import describe_trakt

    assert describe_trakt("en", raw) == en
    assert describe_trakt("it", raw) == it


def test_trakt_error_keys_exist_in_both_languages() -> None:
    root = Path(__file__).parent.parent / "divanarr" / "locales"
    en = {k for k in json.loads((root / "en.json").read_text()) if k.startswith("trakt.error.")}
    it = {k for k in json.loads((root / "it.json").read_text()) if k.startswith("trakt.error.")}
    assert en == it and len(en) == 6
