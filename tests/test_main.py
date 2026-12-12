from unittest.mock import patch

from divanarr.config import load_settings


def test_import_does_not_start_server():
    with patch("uvicorn.run") as run:
        import divanarr.__main__  # noqa: F401

    run.assert_not_called()


def test_main_runs_uvicorn_behind_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PORT", "9123")
    monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin.example.local")
    monkeypatch.setenv("JELLYFIN_APIKEY", "x")
    from divanarr import __main__ as entry

    with patch("uvicorn.run") as run:
        entry.main()

    _, kwargs = run.call_args
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == load_settings().port == 9123
    assert kwargs["server_header"] is False
    assert kwargs["proxy_headers"] is True
    assert kwargs["forwarded_allow_ips"] == "*"
