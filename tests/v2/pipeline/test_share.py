from __future__ import annotations

from urllib.parse import quote

from fastapi.testclient import TestClient

from bili_remote.web import create_app, safe_next_path, share_target_url


def login(client):
    return client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "test-password"},
    )


def test_share_target_url_accepts_bilibili_links_and_share_text():
    assert (
        share_target_url("", "标题 https://www.bilibili.com/video/BV1xx411c7mD。", "")
        == "https://www.bilibili.com/video/BV1xx411c7mD"
    )
    assert share_target_url("", "b23.tv/abc123", "") == "https://b23.tv/abc123"
    assert share_target_url("", "https://evil.example/bilibili.com", "") == ""
    assert (
        share_target_url("", "BV1xx411c7mD", "")
        == "https://www.bilibili.com/video/BV1xx411c7mD"
    )
    assert (
        share_target_url("", "第 3 集 ep123", "")
        == "https://www.bilibili.com/bangumi/play/ep123"
    )


def test_safe_next_path_blocks_external_and_api_destinations():
    assert safe_next_path("/share?text=hello") == "/share?text=hello"
    assert safe_next_path("/settings") == "/settings"
    for value in ("//evil.example", "/\\evil", "/a/../b", "/api/auth/logout", "/%2e%2e/etc"):
        assert safe_next_path(value) == ""


def test_share_page_requires_login_then_returns_to_share(settings):
    app = create_app(settings)
    target = "https://www.bilibili.com/video/BV1xx411c7mD"
    with TestClient(app) as client:
        anonymous = client.get("/share", params={"text": f"标题 {target}"})
        assert anonymous.status_code == 200
        assert "登录后将自动回到" in anonymous.text
        assert anonymous.headers["cache-control"] == "no-store"

        next_path = "/share?" + "text=" + quote(f"标题 {target}")
        response = client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "test-password",
                "next": next_path,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["next"] == next_path

        external = client.post(
            "/api/auth/login",
            json={
                "username": "admin",
                "password": "test-password",
                "next": "//evil.example/share",
            },
        )
        assert external.status_code == 200
        assert external.json()["next"] == ""


def test_authenticated_share_renders_workbench_without_writing_pipeline(settings):
    app = create_app(settings)
    target = "https://www.bilibili.com/video/BV1xx411c7mD"
    with TestClient(app) as client:
        session = login(client)
        client.headers["X-CSRF-Token"] = session.json()["csrf"]
        before = app.state.services.database.fetch_one(
            "SELECT count(*) n FROM pipeline_runs"
        )["n"]
        response = client.get("/share", params={"text": f"分享 {target}"})
        assert response.status_code == 200
        assert f'content="{target}"' in response.text
        assert response.headers["cache-control"] == "no-store"
        after = app.state.services.database.fetch_one(
            "SELECT count(*) n FROM pipeline_runs"
        )["n"]
        assert after == before


def test_share_without_bilibili_link_redirects_home(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/share", params={"text": "没有链接"}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/"
