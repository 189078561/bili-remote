from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from bili_remote.database import Database
from bili_remote.downloaders import DownloaderError, DownloaderService
from bili_remote.security import SecretBox
from bili_remote.web import create_app


def make_service(settings) -> tuple[DownloaderService, Database]:
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    return DownloaderService(database, SecretBox(settings.app_secret)), database


def payload(**overrides):
    data = {
        "name": "家庭 qB",
        "kind": "qbittorrent",
        "host": "192.168.1.20:8080/",
        "username": "admin",
        "password": "qb-test-secret",
        "category": "bili-remote",
        "save_path": "/downloads",
        "paused": True,
        "enabled": True,
        "timeout_seconds": 20,
        "path_mappings": [{"remote": "/downloads", "local": "/mnt/downloads"}],
    }
    data.update(overrides)
    return data


def test_downloader_crud_encrypts_password_and_normalizes_host(settings) -> None:
    service, database = make_service(settings)

    created = service.create(payload())
    downloader_id = created["id"]
    assert created["host"] == "http://192.168.1.20:8080"
    assert created["credential_configured"] is True
    assert created["path_mappings"] == [
        {"remote": "/downloads", "local": "/mnt/downloads"}
    ]
    assert "password" not in created
    assert "qb-test-secret" not in json.dumps(created)

    row = database.fetch_one(
        "SELECT * FROM downloaders WHERE id=?", (downloader_id,)
    )
    assert row is not None
    assert row["password_encrypted"] != "qb-test-secret"
    assert SecretBox(settings.app_secret).decrypt_json(
        row["password_encrypted"]
    ) == "qb-test-secret"

    listed = service.list()
    assert [item["id"] for item in listed] == [downloader_id]

    updated = service.update(
        downloader_id,
        {
            "name": "备用 qB",
            "host": "https://qb.example.com:8443/",
            "enabled": False,
            "path_mappings": [],
        },
    )
    assert updated["name"] == "备用 qB"
    assert updated["host"] == "https://qb.example.com:8443"
    assert updated["enabled"] is False
    assert updated["credential_configured"] is True
    assert updated["path_mappings"] == []
    row = database.fetch_one(
        "SELECT * FROM downloaders WHERE id=?", (downloader_id,)
    )
    assert row is not None
    assert SecretBox(settings.app_secret).decrypt_json(
        row["password_encrypted"]
    ) == "qb-test-secret"

    service.update(downloader_id, {"password": "new-secret"})
    row = database.fetch_one(
        "SELECT * FROM downloaders WHERE id=?", (downloader_id,)
    )
    assert row is not None
    assert SecretBox(settings.app_secret).decrypt_json(
        row["password_encrypted"]
    ) == "new-secret"

    service.delete(downloader_id)
    assert service.list() == []
    with pytest.raises(DownloaderError) as missing:
        service.get(downloader_id)
    assert missing.value.status_code == 404
    assert missing.value.code == "not_found"


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"host": ""},
        {"host": "ftp://qB.local:8080"},
        {"host": "http://user:" + "x" + "@qB.local:8080"},
        {"kind": "transmission"},
        {"timeout_seconds": 2},
        {"path_mappings": [{"remote": "/downloads", "local": ""}]},
    ],
)
def test_downloader_rejects_invalid_values(settings, overrides) -> None:
    service, _ = make_service(settings)
    with pytest.raises(DownloaderError):
        service.create(payload(**overrides))


def qb_transport(accepted_passwords: set[str]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            body = request.content.decode()
            password = ""
            for part in body.split("&"):
                if part.startswith("password="):
                    password = httpx.QueryParams(part).get("password", "")
            if password not in accepted_passwords:
                return httpx.Response(200, text="Fails.")
            return httpx.Response(
                200,
                text="Ok.",
                headers={"set-cookie": "SID=test-session; path=/"},
            )
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v4.6.5")
        if request.url.path == "/api/v2/transfer/info":
            return httpx.Response(
                200, json={"dl_info_speed": 2048, "up_info_speed": 1024}
            )
        return httpx.Response(404)

    return httpx.MockTransport(handle)


def login(client: TestClient, settings) -> None:
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": settings.admin_password},
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]


def test_downloader_api_requires_auth_and_csrf_and_supports_connection_test(
    settings,
) -> None:
    app = create_app(settings)
    transport = qb_transport({"qb-test-secret"})

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    app.state.services.downloaders._client_factory = factory

    with TestClient(app) as client:
        assert client.get("/api/downloaders").status_code == 401

        login(client, settings)
        anonymous_csrf = client.headers.pop("X-CSRF-Token")
        blocked = client.post("/api/downloaders", json=payload())
        assert blocked.status_code == 403
        client.headers["X-CSRF-Token"] = anonymous_csrf

        created_response = client.post("/api/downloaders", json=payload())
        assert created_response.status_code == 200, created_response.text
        created = created_response.json()
        assert created["credential_configured"] is True
        assert "password" not in created
        assert "qb-test-secret" not in created_response.text

        listed = client.get("/api/downloaders")
        assert listed.status_code == 200
        assert listed.json()[0]["host"] == "http://192.168.1.20:8080"
        assert "qb-test-secret" not in listed.text

        test_payload = payload(password="")
        test_payload["id"] = created["id"]
        tested = client.post("/api/downloaders/test", json=test_payload)
        assert tested.status_code == 200, tested.text
        assert tested.json()["version"] == "v4.6.5"
        assert tested.json()["download_speed"] == 2048

        saved_test = client.post(f"/api/downloaders/{created['id']}/test")
        assert saved_test.status_code == 200, saved_test.text
        assert saved_test.json()["version"] == "v4.6.5"

        wrong_password = dict(test_payload, password="wrong-password")
        failed = client.post("/api/downloaders/test", json=wrong_password)
        assert failed.status_code == 502
        assert failed.json()["code"] == "auth_failed"
        assert "wrong-password" not in failed.text
        assert "qb-test-secret" not in failed.text

        patched = client.patch(
            f"/api/downloaders/{created['id']}",
            json={"name": "改名后的 qB", "enabled": False},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "改名后的 qB"
        assert patched.json()["enabled"] is False
        assert patched.json()["credential_configured"] is True

        deleted = client.delete(f"/api/downloaders/{created['id']}")
        assert deleted.status_code == 200
        assert client.get("/api/downloaders").json() == []
        assert client.post(
            f"/api/downloaders/{created['id']}/test"
        ).status_code == 404


def test_default_downloader_is_unique(settings) -> None:
    service, database = make_service(settings)
    first = service.create(payload(name="第一个", is_default=True))
    second = service.create(payload(name="第二个", is_default=True))
    assert service.default_id() == second["id"]
    assert database.fetch_one(
        "SELECT count(*) n FROM downloaders WHERE is_default=1"
    )["n"] == 1

    updated = service.update(first["id"], {"is_default": True})
    assert updated["is_default"] is True
    assert service.default_id() == first["id"]
    assert database.fetch_one(
        "SELECT count(*) n FROM downloaders WHERE is_default=1"
    )["n"] == 1

    service.update(first["id"], {"enabled": False})
    assert service.default_id() == second["id"]


def qb_add_transport(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/auth/login":
            values = httpx.QueryParams(request.content.decode())
            if values.get("password") != "qb-test-secret":
                return httpx.Response(200, text="Fails.")
            return httpx.Response(
                200,
                text="Ok.",
                headers={"set-cookie": "SID=test-session; path=/"},
            )
        if request.url.path == "/api/v2/torrents/add":
            return httpx.Response(200, text="Ok.")
        return httpx.Response(404)

    return httpx.MockTransport(handle)


def test_add_torrent_logs_in_and_uploads_multipart(settings) -> None:
    service, _ = make_service(settings)
    requests: list[httpx.Request] = []
    transport = qb_add_transport(requests)

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(base_url=base_url, timeout=timeout, transport=transport)

    service._client_factory = factory
    downloader = service.create(
        payload(paused=True, category="pt-seed", save_path="/data/seed")
    )
    result = service.add_torrent(
        downloader["id"], b"d4:infoe", "release", paused=False
    )
    assert result["filename"] == "release.torrent"
    assert result["paused"] is False

    login_request, add_request = requests
    assert login_request.url.path == "/api/v2/auth/login"
    assert add_request.url.path == "/api/v2/torrents/add"
    body = add_request.content
    assert b'name="torrents"; filename="release.torrent"' in body
    assert b'name="category"' in body and b"pt-seed" in body
    assert b'name="savepath"' in body and b"/data/seed" in body
    assert b'name="paused"' in body and b"false" in body


def test_add_torrent_reports_login_and_add_failures(settings) -> None:
    service, _ = make_service(settings)

    def failing_login(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(200, text="Fails.")
        return httpx.Response(500)

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=httpx.MockTransport(failing_login),
        )

    service._client_factory = factory
    downloader = service.create(payload())
    with pytest.raises(DownloaderError) as login_error:
        service.add_torrent(downloader["id"], b"d4:infoe", "release.torrent")
    assert login_error.value.code == "auth_failed"

    def rejected(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=ok; path=/"}
            )
        return httpx.Response(200, text="Invalid torrent")

    def rejected_factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=httpx.MockTransport(rejected),
        )

    service._client_factory = rejected_factory
    with pytest.raises(DownloaderError) as add_error:
        service.add_torrent(downloader["id"], b"d4:infoe", "release.torrent")
    assert add_error.value.code == "add_failed"
    assert "Invalid torrent" in str(add_error.value)


def test_list_torrents_logs_in_and_normalizes_qb_payload(settings) -> None:
    service, _ = make_service(settings)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=list; path=/"}
            )
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(
                200,
                json=[
                    {
                        "hash": "A" * 40,
                        "name": "示例合集",
                        "total_size": 12_345,
                        "progress": 1,
                        "state": "stalledUP",
                        "category": "pt-seed",
                        "save_path": "/data/seed",
                        "tracker": "http://tracker.example/announce",
                        "ratio": 2.5,
                        "dlspeed": 0,
                        "upspeed": 1024,
                        "uploaded": 2048,
                        "added_on": 1700000000,
                    },
                    {"hash": "", "name": "ignored"},
                ],
            )
        return httpx.Response(404)

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=httpx.MockTransport(handle),
        )

    service._client_factory = factory
    downloader = service.create(payload())
    torrents = service.list_torrents(downloader["id"], limit=50)

    assert len(torrents) == 1
    torrent = torrents[0]
    assert torrent["info_hash"] == "a" * 40
    assert torrent["name"] == "示例合集"
    assert torrent["size_bytes"] == 12_345
    assert torrent["status"] == "seeding"
    assert torrent["state"] == "stalledUP"
    assert torrent["category"] == "pt-seed"
    assert torrent["tracker"] == "http://tracker.example/announce"
    assert torrent["ratio"] == 2.5
    assert torrent["upload_speed"] == 1024
    assert torrent["downloader_name"] == "家庭 qB"
    assert torrent["downloader_host"] == "http://192.168.1.20:8080"
    assert torrent["added_on"].startswith("2023-11-")

    login_request, list_request = requests
    assert login_request.url.path == "/api/v2/auth/login"
    assert list_request.url.path == "/api/v2/torrents/info"
    assert list_request.url.params["limit"] == "50"
    assert list_request.url.params["sort"] == "added_on"


def test_list_torrents_uses_whitelisted_qb_when_password_is_unreadable(
    settings,
) -> None:
    service, database = make_service(settings)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(
                200,
                json=[{"hash": "e" * 40, "name": "免登录种子", "state": "uploading"}],
            )
        return httpx.Response(403)

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=httpx.MockTransport(handle),
        )

    service._client_factory = factory
    downloader = service.create(payload())
    database.execute(
        "UPDATE downloaders SET password_encrypted=? WHERE id=?",
        ("unreadable", downloader["id"]),
    )
    torrents = service.list_torrents(downloader["id"])

    assert [item["info_hash"] for item in torrents] == ["e" * 40]
    assert [request.url.path for request in requests] == ["/api/v2/torrents/info"]


def test_add_torrent_uses_whitelisted_qb_when_password_is_unreadable(
    settings,
) -> None:
    service, database = make_service(settings)
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=white; path=/"}
            )
        if request.url.path == "/api/v2/torrents/add":
            return httpx.Response(200, text="Ok.")
        return httpx.Response(404)

    def factory(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=httpx.MockTransport(handle),
        )

    service._client_factory = factory
    downloader = service.create(payload())
    database.execute(
        "UPDATE downloaders SET password_encrypted=? WHERE id=?",
        ("unreadable", downloader["id"]),
    )
    result = service.add_torrent(downloader["id"], b"d4:infoe", "release.torrent")

    assert result["filename"] == "release.torrent"
    assert [request.url.path for request in requests] == [
        "/api/v2/auth/login",
        "/api/v2/torrents/add",
    ]
