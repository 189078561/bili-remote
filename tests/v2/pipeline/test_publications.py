from __future__ import annotations

import json
import stat
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from bili_remote.database import Database
from bili_remote.downloaders import DownloaderService
from bili_remote.file_service import FileService
from bili_remote.security import SecretBox
from bili_remote.torrents import TorrentService
from bili_remote.v2.cookiecloud import CookieCloudError, CookieCloudService
from bili_remote.v2.naming.errors import NamingError
from bili_remote.v2.pipeline.repository import PipelineRepository
from bili_remote.v2.publications import PublicationRepository, PublicationService
from bili_remote.web import create_app


def client_factory(handler):
    def build(base_url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=base_url,
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            follow_redirects=True,
        )

    return build


def build_database(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    return database


def create_pipeline(database, *, status="ready"):
    repository = PipelineRepository(database)
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    run, created = repository.create_run(
        source_url=url, active_key=url, api_mode="web", scope="auto"
    )
    assert created
    repository.update_run(run["id"], status=status, stage="publish")
    repository.save_snapshot(
        run["id"],
        {
            "release_title": "测试主标题",
            "subtitle": "测试副标题",
            "overview": "简介",
            "bbcode": "[b]简介[/b]",
            "warnings": [],
        },
    )
    return repository, run


def create_torrent(settings, database):
    source = settings.download_root / "synthetic-episode.mkv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"synthetic media payload")
    torrents = TorrentService(FileService(settings, database), database)
    return torrents.create(
        {
            "source_root_key": "downloads",
            "source_relative_path": source.name,
            "output_relative_path": "",
            "filename": "synthetic-episode.torrent",
            "piece_length": "auto",
            "private": True,
            "trackers": [],
        }
    )


def build_publication_service(settings, database, handler):
    secrets = SecretBox(settings.app_secret)
    files = FileService(settings, database)
    torrents = TorrentService(files, database)
    downloaders = DownloaderService(
        database, secrets, client_factory=client_factory(handler)
    )
    cookiecloud = CookieCloudService(
        database, secrets, client_factory=client_factory(handler)
    )
    service = PublicationService(
        settings,
        database,
        secrets,
        cookiecloud,
        downloaders,
        torrents,
        client_factory=client_factory(handler),
    )
    service.bind_enqueue(lambda identifier: None)
    return service


def publication_payload(pipeline_id: str, torrent_build_id: int, downloader_id: int):
    return {
        "pipeline_id": pipeline_id,
        "torrent_build_id": torrent_build_id,
        "downloader_id": downloader_id,
        "title": "测试主标题",
        "subtitle": "测试副标题",
        "description": "[b]简介[/b]",
        "source_url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "category": "401",
        "medium": "10",
        "video_codec": "7",
        "audio_codec": "1",
        "resolution": "5",
        "team": "1",
        "tags": ["动画", "测试"],
        "paused": False,
    }


def test_cookiecloud_syncs_multiple_sites_and_keeps_credential_on_failure(
    settings,
) -> None:
    database = build_database(settings)
    secrets = SecretBox(settings.app_secret)
    database.update_settings(
        {
            "cookiecloud_url": "cookie.test:8088",
            "cookiecloud_key": "SYNC-KEY",
        }
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/get/SYNC-KEY"
        assert json.loads(request.content) == {}
        return httpx.Response(
            200,
            json={
                "cookie_data": {
                    "example.com": [{"name": "ignored", "value": "1"}],
                    "hdvideo.top": [
                        {"name": "uid", "value": "42"},
                        {"name": "pass", "value": "secret"},
                    ],
                }
            },
        )

    service = CookieCloudService(
        database, secrets, client_factory=client_factory(handler)
    )
    empty = service.status()
    assert empty["configured"] is True
    assert empty["items"] == []

    result = service.sync()
    assert result["updated_count"] == 0
    assert result["created_count"] == 2
    assert service.stored_credential("hdv") == "uid=42; pass=secret"
    status = service.status()
    sites = {item["site"]: item for item in status["items"]}
    assert sites["hdv"]["last_status"] == "ok"
    assert sites["hdv"]["credential_configured"] is True
    assert sites["hdv"]["base_url"] == "https://hdvideo.top"
    assert sites["example.com"]["credential_configured"] is True
    assert len(requests) == 1

    again = service.sync()
    assert again["updated_count"] == 2
    assert again["created_count"] == 0

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    failing_service = CookieCloudService(
        database, secrets, client_factory=client_factory(failing)
    )
    with pytest.raises(CookieCloudError) as error:
        failing_service.sync()
    assert error.value.code == "sync_failed"
    assert failing_service.stored_credential("hdv") == "uid=42; pass=secret"
    failed_status = failing_service.status()
    failed_sites = {item["site"]: item for item in failed_status["items"]}
    assert failed_sites["hdv"]["last_status"] == "error"
    assert failed_sites["hdv"]["credential_configured"] is True


def test_publication_upload_resolve_and_seed_with_mock_transport(settings) -> None:
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    repository.add_artifact(
        run["id"],
        identifier="torrent-artifact",
        kind="torrent",
        url=f"/api/torrents/{build['id']}/file",
        record_id=build["id"],
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/upload.php":
            assert request.headers["cookie"] == "uid=42; pass=secret"
            body = request.content
            assert body.count(b'name="tags[4][]"') == 2
            assert "动画".encode() in body and "测试".encode() in body
            return httpx.Response(
                200, text='<a href="/details.php?id=42">detail</a>'
            )
        if path == "/details.php":
            return httpx.Response(
                200,
                text=(
                    '<a href="https://hdvideo.top/download.php?id=42&torrent=1">'
                    "download</a>"
                ),
            )
        if path == "/download.php":
            return httpx.Response(200, content=b"d4:infoe")
        if request.url.host == "qb.test":
            if path == "/api/v2/auth/login":
                return httpx.Response(
                    200, text="Ok.", headers={"Set-Cookie": "SID=seed; Path=/"}
                )
            if path == "/api/v2/torrents/add":
                assert b'name="torrents"' in request.content
                return httpx.Response(200, text="Ok.")
        return httpx.Response(404, text="unexpected")

    service = build_publication_service(settings, database, handler)
    service.cookiecloud.create_site(
        {"site": "hdv", "nickname": "HDV", "base_url": "https://hdvideo.top"}
    )
    database.execute(
        """
        UPDATE pt_site_credentials
        SET credential_encrypted=?, last_status='ok', updated_at=?
        WHERE site='hdv'
        """,
        (SecretBox(settings.app_secret).encrypt_json("uid=42; pass=secret"), "2026-12-05T00:00:00+00:00"),
    )
    service.cookiecloud.sync = lambda: {"updated_count": 1, "unmatched_count": 0, "message": "ok"}  # type: ignore[method-assign]
    downloader = service.downloaders.create(
        {
            "name": "测试 qB",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "category": "bili-remote",
            "paused": False,
            "enabled": True,
            "is_default": True,
            "timeout_seconds": 10,
        }
    )
    publication = service.create(
        publication_payload(run["id"], int(build["id"]), int(downloader["id"]))
    )
    result = service.execute(int(publication["id"]), lambda: False)

    assert result["status"] == "seeding"
    assert result["hdv_url"] == "https://hdvideo.top/details.php?id=42"
    assert result["result"]["seed"]["filename"] == "official.torrent"
    record = database.fetch_one(
        "SELECT official_torrent_path,result_json FROM pt_publications WHERE id=?",
        (publication["id"],),
    )
    official_path = Path(record["official_torrent_path"])
    assert official_path.is_file()
    assert stat.S_IMODE(official_path.stat().st_mode) == 0o600
    assert json.loads(record["result_json"])["official_torrent_size"] == 8
    add_requests = [
        request
        for request in requests
        if request.url.path == "/api/v2/torrents/add"
    ]
    assert len(add_requests) == 1
    assert b"paused" in add_requests[0].content


def test_publication_resolve_clears_previous_official_torrent(settings) -> None:
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    service = build_publication_service(
        settings, database, lambda request: httpx.Response(404)
    )
    publication = service.repository.create(
        pipeline_id=run["id"],
        torrent_build_id=int(build["id"]),
        downloader_id=None,
        input_data=publication_payload(run["id"], int(build["id"]), 1),
    )
    service.repository.update(
        int(publication["id"]),
        status="needs_review",
        hdv_url="https://hdvideo.top/details.php?id=1",
        official_torrent_path="/tmp/old-official.torrent",
        result={"official_torrent_size": 123},
    )

    resolved = service.resolve(
        int(publication["id"]),
        {"hdv_url": "https://hdvideo.top/details.php?id=2"},
    )
    assert resolved["status"] == "uploaded"
    assert resolved["hdv_url"] == "https://hdvideo.top/details.php?id=2"
    assert resolved["official_torrent_available"] is False
    assert "official_torrent_size" not in resolved["result"]


def test_seed_failed_can_retry_seed_but_not_reupload(settings) -> None:
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    service = build_publication_service(
        settings, database, lambda request: httpx.Response(404)
    )
    downloader = service.downloaders.create(
        {
            "name": "测试 qB",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
        }
    )
    publication = service.repository.create(
        pipeline_id=run["id"],
        torrent_build_id=int(build["id"]),
        downloader_id=int(downloader["id"]),
        input_data=publication_payload(run["id"], int(build["id"]), int(downloader["id"])),
    )
    service.repository.update(
        int(publication["id"]),
        status="seed_failed",
        hdv_url="https://hdvideo.top/details.php?id=42",
        official_torrent_path="/tmp/official.torrent",
        error="做种失败",
    )

    with pytest.raises(NamingError) as error:
        service.retry(int(publication["id"]))
    assert error.value.code == "retry_seed_required"

    retried = service.retry_seed(int(publication["id"]))
    assert retried["status"] == "uploaded"


def test_publication_and_cookiecloud_api_do_not_return_credentials(settings) -> None:
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    secrets = SecretBox(settings.app_secret)
    database.execute(
        """
        INSERT INTO pt_site_credentials(
            site,nickname,base_url,credential_encrypted,last_sync_at,last_status,last_error,created_at,updated_at
        ) VALUES ('hdv','HDV','https://hdvideo.top',?,'2026-12-05T00:00:00+00:00','ok',NULL,'2026-12-05T00:00:00+00:00','2026-12-05T00:00:00+00:00')
        """,
        (secrets.encrypt_json("uid=42; pass=secret"),),
    )
    publication = PublicationRepository(database).create(
        pipeline_id=run["id"],
        torrent_build_id=int(build["id"]),
        downloader_id=None,
        input_data=publication_payload(run["id"], int(build["id"]), 1),
    )

    app = create_app(settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "test-password"},
        )
        assert login.status_code == 200
        client.headers["X-CSRF-Token"] = login.json()["csrf"]
        status = client.get("/api/v2/cookiecloud/status")
        assert status.status_code == 200
        detail = client.get(f"/api/v2/pt/publications/{publication['id']}")
        assert detail.status_code == 200
        combined = status.text + detail.text
        assert "uid=42" not in combined
        assert "pass=secret" not in combined
        assert "credential_encrypted" not in combined
        assert "official_torrent_path" not in combined
        assert status.json()["items"][0]["credential_configured"] is True


def test_published_seed_record_captures_site_upload_and_torrent_info(settings) -> None:
    """A resolved official torrent records the site, upload and seed metadata."""
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    repository.add_artifact(
        run["id"],
        identifier="torrent-artifact",
        kind="torrent",
        url=f"/api/torrents/{build['id']}/file",
        record_id=build["id"],
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/get/SYNC-KEY":
            return httpx.Response(
                200,
                json={
                    "cookie_data": {
                        "hdvideo.top": [{"name": "uid", "value": "42"}]
                    }
                },
            )
        if request.url.path == "/upload.php":
            return httpx.Response(
                200,
                text="https://hdvideo.top/details.php?id=42",
                headers={"location": "https://hdvideo.top/details.php?id=42"},
            )
        if request.url.path == "/details.php":
            return httpx.Response(
                200, text='<a href="https://hdvideo.top/download.php?id=42">torrent</a>'
            )
        if request.url.path == "/download.php":
            return httpx.Response(
                200, content=b"d8:announce16:http://a.example4:infod6:lengthi10e4:name12:test.torrent12:piece lengthi16384e6:pieces0:ee"
            )
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"Set-Cookie": "SID=seed; Path=/"}
            )
        if request.url.path == "/api/v2/torrents/add":
            return httpx.Response(200, text="Ok.")
        return httpx.Response(404)

    service = build_publication_service(settings, database, handler)
    database.update_settings(
        {"cookiecloud_url": "cookie.test:8088", "cookiecloud_key": "SYNC-KEY"}
    )
    service.cookiecloud.create_site(
        {"site": "hdv", "nickname": "HDV", "base_url": "https://hdvideo.top"}
    )
    downloader = service.downloaders.create(
        {
            "name": "主 qB",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
        }
    )
    publication = service.create(
        publication_payload(run["id"], int(build["id"]), int(downloader["id"]))
    )
    assert publication["status"] in {"queued", "uploading"}
    result = service.execute(int(publication["id"]), lambda: False)
    assert result["status"] == "seeding"
    assert result["site"] == "hdv"
    assert result["site_name"] == "HDV"

    seeds = service.seed_records(publication_id=int(publication["id"]))["items"]
    assert len(seeds) == 1
    seed = seeds[0]
    assert seed["publication_id"] == publication["id"]
    assert seed["status"] == "seeding"
    assert seed["downloader_name"] == "主 qB"
    assert seed["downloader_host"] == "http://qb.test:8080"
    assert seed["filename"] == "official.torrent"
    assert seed["info_hash"]
    assert len(seed["info_hash"]) == 40
    assert seed["size_bytes"] == 10
    assert seed["file_count"] == 1
    assert seed["announce"] == "http://a.example"
    assert seed["save_path"] == ""
    assert seed["category"] == ""
    assert seed["paused"] is False
    assert seed["torrent_available"] is True
    assert "torrent_path" not in seed
    assert seed["publication"] is not None
    assert seed["publication"]["site"] == "hdv"


def test_publications_api_can_list_published_seeds(settings) -> None:
    """The published-seeds page endpoint returns decoded seed records."""
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    service = build_publication_service(
        settings, database, lambda request: httpx.Response(404)
    )
    downloader = service.downloaders.create(
        {
            "name": "qB 测试",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
        }
    )
    publication = service.repository.create(
        pipeline_id=run["id"],
        torrent_build_id=int(build["id"]),
        downloader_id=int(downloader["id"]),
        input_data=publication_payload(run["id"], int(build["id"]), int(downloader["id"])),
    )
    seed = service.repository.create_seed_record(
        publication_id=int(publication["id"]),
        downloader_id=int(downloader["id"]),
        seed={
            "filename": "official.torrent",
            "paused": False,
            "category": "bili-remote",
            "save_path": "/downloads",
            "downloader_name": "qB 测试",
            "downloader_host": "http://qb.test:8080",
        },
        torrent_meta={
            "info_hash": "a" * 40,
            "name": "test.torrent",
            "size_bytes": 1024,
            "file_count": 2,
            "announce": "http://tracker.example",
        },
    )
    assert seed["id"] > 0
    service.repository.update(
        int(publication["id"]),
        status="seeding",
        site="hdv",
        site_name="HDV",
    )

    app = create_app(settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "test-password"},
        )
        assert login.status_code == 200
        client.headers["X-CSRF-Token"] = login.json()["csrf"]
        response = client.get("/api/v2/pt/seeds")
        assert response.status_code == 200
        payload = response.json()
        assert payload["items"]
        item = payload["items"][0]
        assert item["info_hash"] == "a" * 40
        assert item["size_bytes"] == 1024
        assert item["file_count"] == 2
        assert item["announce"] == "http://tracker.example"
        assert item["publication"]["site_name"] == "HDV"
        assert item["publication"]["hdv_url"] == ""

        filtered = client.get(f"/api/v2/pt/seeds?publication_id={publication['id']}")
        assert filtered.status_code == 200
        assert len(filtered.json()["items"]) == 1


def test_seeding_torrents_api_reports_downloader_errors_and_keeps_records(
    settings,
) -> None:
    """A disconnected downloader does not hide recorded seeds or leak details."""
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    service = build_publication_service(
        settings, database, lambda request: httpx.Response(404)
    )
    downloader = service.downloaders.create(
        {
            "name": "离线 qB",
            "host": "http://127.0.0.1:1",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
            "timeout_seconds": 3,
        }
    )
    publication = service.repository.create(
        pipeline_id=run["id"],
        torrent_build_id=int(build["id"]),
        downloader_id=int(downloader["id"]),
        input_data={"title": "离线记录"},
    )
    service.repository.update(
        int(publication["id"]),
        status="seeding",
        site="hdv",
        site_name="HDV",
    )
    service.repository.create_seed_record(
        publication_id=int(publication["id"]),
        downloader_id=int(downloader["id"]),
        seed={"filename": "offline.torrent"},
        torrent_meta={"info_hash": "d" * 40, "size_bytes": 512},
    )

    app = create_app(settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "test-password"},
        )
        assert login.status_code == 200
        client.headers["X-CSRF-Token"] = login.json()["csrf"]
        response = client.get("/api/v2/pt/seeding-torrents")

    assert response.status_code == 200
    payload = response.json()
    assert payload["downloader_count"] == 1
    assert len(payload["errors"]) == 1
    assert payload["errors"][0]["downloader_name"] == "离线 qB"
    assert "password" not in payload["errors"][0]["message"]
    item = payload["items"][0]
    assert item["info_hash"] == "d" * 40
    assert item["in_downloader"] is False
    assert item["sites"][0]["site_name"] == "HDV"


def test_seeding_torrents_groups_same_content_across_sites(settings) -> None:
    """Five qB copies of one release become one card with five site tags."""
    database = build_database(settings)
    handler_items = [
        {
            "hash": "f" * 40,
            "name": "同一部影片.2160p.WEB-DL.mp4",
            "total_size": 4096,
            "progress": 1,
            "state": "uploading",
            "tracker": "https://tracker.ptchdbits.co/announce/passkey",
            "uploaded": 100,
            "added_on": 1700000003,
        },
        {
            "hash": "g" * 40,
            "name": "同一部影片.2160p.WEB-DL.mp4",
            "total_size": 4096,
            "progress": 1,
            "state": "stalledUP",
            "tracker": "https://hdvideo.top/announce/passkey",
            "uploaded": 200,
            "added_on": 1700000002,
        },
        {
            "hash": "h" * 40,
            "name": "同一部影片.2160p.WEB-DL.mp4",
            "total_size": 4096,
            "progress": 1,
            "state": "pausedUP",
            "tracker": "https://tracker.pterclub.net/announce/passkey",
            "uploaded": 300,
            "added_on": 1700000001,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=group; path=/"}
            )
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(200, json=handler_items)
        return httpx.Response(404)

    service = build_publication_service(settings, database, handler)
    service.downloaders.create(
        {
            "name": "发种 qB",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
        }
    )

    result = service.seeding_torrents(limit=200)
    assert result["errors"] == []
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["name"] == "同一部影片.2160p.WEB-DL.mp4"
    assert item["size_bytes"] == 4096
    assert item["torrent_count"] == 3
    assert item["status"] == "seeding"
    assert item["uploaded_bytes"] == 600
    assert item["ratio"] == pytest.approx(600 / 4096)
    assert item["progress"] == 1
    assert [hash["info_hash"] for hash in item["info_hashes"]] == [
        "f" * 40,
        "g" * 40,
        "h" * 40,
    ]
    assert sorted(site["site_name"] for site in item["sites"]) == [
        "HDV",
        "PTCHDBITS",
        "PTERCLUB",
    ]


def test_published_seeds_page_and_assets_are_served(settings) -> None:
    """The advanced-tool page is linked into the shell with its own assets."""
    app = create_app(settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "test-password"},
        )
        assert login.status_code == 200

        page = client.get("/")
        assert page.status_code == 200
        assert 'id="seeds-view"' in page.text
        assert 'data-view="seeds"' in page.text
        assert "/static/v2/published/seeds.js" in page.text

        css = client.get("/static/v2/published/seeds.css")
        assert css.status_code == 200
        assert ".seed-card" in css.text

        script = client.get("/static/v2/published/seeds.js")
        assert script.status_code == 200
        assert "/api/v2/pt/seeding-torrents?" in script.text


def test_seeding_torrents_merges_qb_torrents_with_all_site_records(settings) -> None:
    """Every torrent in the seed downloader is returned with multi-site tags."""
    database = build_database(settings)
    repository, run = create_pipeline(database)
    build = create_torrent(settings, database)
    info_hash = "b" * 40
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v2/auth/login":
            return httpx.Response(
                200, text="Ok.", headers={"set-cookie": "SID=seeds; path=/"}
            )
        if request.url.path == "/api/v2/torrents/info":
            return httpx.Response(
                200,
                json=[
                    {
                        "hash": info_hash,
                        "name": "多站点种子",
                        "total_size": 4096,
                        "progress": 1,
                        "state": "uploading",
                        "category": "pt-seed",
                        "save_path": "/data/seed",
                        "tracker": "http://tracker.example/announce",
                        "ratio": 1.5,
                        "dlspeed": 0,
                        "upspeed": 2048,
                        "uploaded": 6144,
                        "added_on": 1700000000,
                    },
                    {
                        "hash": "c" * 40,
                        "name": "未记录种子",
                        "total_size": 2048,
                        "progress": 1,
                        "state": "pausedUP",
                        "tracker": "http://tracker.pterclub.net/announce/passkey",
                        "added_on": 1700000100,
                    },
                ],
            )
        return httpx.Response(404)

    service = build_publication_service(settings, database, handler)
    downloader = service.downloaders.create(
        {
            "name": "发种 qB",
            "host": "http://qb.test:8080",
            "username": "admin",
            "password": "password",
            "enabled": True,
            "is_default": True,
        }
    )
    for site, site_name, endpoint in (
        ("hdv", "HDV", "https://hdvideo.top/details.php?id=1"),
        ("abc", "ABC", "https://abc.example/details.php?id=2"),
    ):
        publication = service.repository.create(
            pipeline_id=run["id"],
            torrent_build_id=int(build["id"]),
            downloader_id=int(downloader["id"]),
            input_data={"title": "多站点种子", "subtitle": "测试副标题"},
        )
        service.repository.update(
            int(publication["id"]),
            status="seeding",
            site=site,
            site_name=site_name,
            hdv_url=endpoint,
            result={"uploaded_at": "2026-01-01T00:00:00+00:00"},
        )
        service.repository.create_seed_record(
            publication_id=int(publication["id"]),
            downloader_id=int(downloader["id"]),
            seed={
                "filename": "multi.torrent",
                "downloader_name": "发种 qB",
                "downloader_host": "http://qb.test:8080",
            },
            torrent_meta={
                "info_hash": info_hash,
                "size_bytes": 4096,
                "file_count": 3,
                "announce": "http://tracker.example/announce",
            },
        )

    result = service.seeding_torrents(limit=200)
    assert result["errors"] == []
    assert result["downloader_count"] == 1
    by_hash = {item["info_hash"]: item for item in result["items"]}
    assert set(by_hash) == {info_hash, "c" * 40}

    published = by_hash[info_hash]
    assert published["recorded"] is True
    assert published["source"] == "downloader"
    assert published["name"] == "多站点种子"
    assert published["status"] == "seeding"
    assert published["file_count"] == 3
    assert [
        (
            site["site"],
            site["site_name"],
            site["hdv_url"],
            site["status"],
            site["title"],
            site["subtitle"],
            site["uploaded_at"],
        )
        for site in sorted(published["sites"], key=lambda item: item["site"])
    ] == [
        (
            "abc",
            "ABC",
            "https://abc.example/details.php?id=2",
            "seeding",
            "多站点种子",
            "测试副标题",
            "2026-01-01T00:00:00+00:00",
        ),
        (
            "hdv",
            "HDV",
            "https://hdvideo.top/details.php?id=1",
            "seeding",
            "多站点种子",
            "测试副标题",
            "2026-01-01T00:00:00+00:00",
        ),
    ]

    unrecorded = by_hash["c" * 40]
    assert unrecorded["recorded"] is False
    assert unrecorded["sites"] == [
        {
            "publication_id": None,
            "site": "pterclub",
            "site_name": "PTERCLUB",
            "hdv_url": "",
            "status": "inferred",
            "title": "",
            "subtitle": "",
            "uploaded_at": "",
            "inferred": True,
        }
    ]
    assert unrecorded["status"] == "paused"
    assert unrecorded["in_downloader"] is True
    assert any(
        request.url.path == "/api/v2/torrents/info" for request in requests
    )
