import io
import zipfile

from fastapi.testclient import TestClient

PREFS = {"theme": "dark"}


def _post(client: TestClient, headers: dict[str, str]):
    # HX-Request keeps the 204 + HX-Refresh path; these tests are about the origin check only.
    return client.post("/prefs", data=PREFS, headers={"HX-Request": "true", **headers})


def test_requests_without_origin_headers_pass(client: TestClient) -> None:
    assert _post(client, {}).status_code == 204


def test_same_origin_passes(client: TestClient) -> None:
    assert _post(client, {"Origin": "http://testserver"}).status_code == 204
    assert _post(client, {"Sec-Fetch-Site": "same-origin"}).status_code == 204
    assert _post(client, {"Sec-Fetch-Site": "none"}).status_code == 204


def _client_for(settings, hosts: tuple[str, ...]) -> TestClient:
    from dataclasses import replace

    from divanarr.web.app import create_app

    app = create_app(replace(settings, allowed_hosts=hosts), sources=[], start_background=False)
    return TestClient(app)


def test_same_origin_with_default_or_explicit_port_passes(settings) -> None:
    with _client_for(settings, ("testserver", "divanarr.example.local")) as named:
        assert _post(named, {"Origin": "http://testserver:80"}).status_code == 204
        headers = {"Host": "divanarr.example.local:8090", "Origin": "http://divanarr.example.local:8090"}
        assert _post(named, headers).status_code == 204
        headers = {"Host": "divanarr.example.local", "Origin": "https://divanarr.example.local"}
        assert _post(named, headers).status_code == 204
    with _client_for(settings, ()) as by_ip:  # the default: IP literals and localhost
        headers = {"Host": "[::1]:8090", "Origin": "http://[::1]:8090"}
        assert _post(by_ip, headers).status_code == 204
        headers = {"Host": "192.0.2.10:8090", "Origin": "http://192.0.2.10:8090"}
        assert _post(by_ip, headers).status_code == 204


def test_cross_site_fetch_metadata_is_rejected(client: TestClient) -> None:
    response = _post(client, {"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


def test_foreign_origin_is_rejected(client: TestClient) -> None:
    assert _post(client, {"Origin": "https://evil.example.local"}).status_code == 403
    assert _post(client, {"Origin": "http://testserver:8091"}).status_code == 403
    assert _post(client, {"Origin": "null"}).status_code == 403


def test_plain_form_post_from_foreign_origin_is_rejected(client: TestClient) -> None:
    response = client.post("/prefs", data=PREFS, follow_redirects=False,
                           headers={"Origin": "https://evil.example.local"})
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


def test_plain_form_post_with_cross_site_fetch_metadata_is_rejected(client: TestClient) -> None:
    response = client.post("/prefs", data=PREFS, follow_redirects=False,
                           headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


def test_safe_methods_are_never_blocked(client: TestClient) -> None:
    headers = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example.local"}
    assert client.get("/healthz", headers=headers).status_code == 200


def test_cross_site_restore_is_rejected_before_touching_data(client: TestClient) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("divanarr.db", b"x")
    response = client.post(
        "/settings/restore",
        files={"file": ("backup.zip", buffer.getvalue(), "application/zip")},
        headers={"Origin": "https://evil.example.local", "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403
