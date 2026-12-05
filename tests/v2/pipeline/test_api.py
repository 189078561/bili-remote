from __future__ import annotations

from fastapi.testclient import TestClient

from bili_remote.web import create_app


def login(client):
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "test-password"},
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return response.json()


def test_pipeline_create_requires_login_and_csrf(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/v2/pipelines").status_code == 401
        login(client)
        token = client.headers.pop("X-CSRF-Token")
        denied = client.post(
            "/api/v2/pipelines",
            json={"url": "https://www.bilibili.com/video/BV1xx411c7mD"},
        )
        assert denied.status_code == 403
        client.headers["X-CSRF-Token"] = token
        invalid = client.post("/api/v2/pipelines", json={"url": "not a bilibili link"})
        assert invalid.status_code == 422, invalid.text
        assert invalid.json()["detail"]["code"] == "invalid_url"
        assert app.state.services.database.fetch_one(
            "SELECT count(*) n FROM pipeline_runs"
        )["n"] == 0


def test_pipeline_list_validation_and_missing_run(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        login(client)
        assert client.get("/api/v2/pipelines").json() == {"items": []}
        assert client.get("/api/v2/pipelines?status=unknown").status_code == 422
        missing = client.get("/api/v2/pipelines/missing")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "pipeline_not_found"
        assert client.post("/api/v2/pipelines/missing/retry").status_code == 404
        assert client.post("/api/v2/pipelines/missing/cancel").status_code == 404
        assert client.delete("/api/v2/pipelines/missing").status_code == 404


def test_pipeline_delete_requires_login_and_csrf(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.delete("/api/v2/pipelines/x").status_code == 401
        login(client)
        token = client.headers.pop("X-CSRF-Token")
        assert client.delete("/api/v2/pipelines/x").status_code == 403
        client.headers["X-CSRF-Token"] = token


def test_pipeline_delete_removes_run_items_artifacts_and_snapshot(settings):
    from bili_remote.v2.pipeline.repository import PipelineRepository

    app = create_app(settings)
    repository = PipelineRepository(app.state.services.database)
    with TestClient(app) as client:
        login(client)
        run, created = repository.create_run(
            source_url="https://www.bilibili.com/video/BV1xx411c7mD",
            active_key="https://www.bilibili.com/video/BV1xx411c7mD",
            api_mode="web",
            scope="auto",
        )
        assert created
        repository.update_run(
            run["id"],
            state={"steps": {}, "attempt": 0, "owner": "owner"},
        )
        repository.add_items(
            run["id"],
            [
                {
                    "job_id": 1,
                    "source_url": run["source_url"],
                    "title": "Item",
                    "status": "completed",
                }
            ],
        )
        repository.add_artifact(
            run["id"],
            identifier="artifact-1",
            kind="torrent",
            url="/api/torrents/1/file",
        )
        repository.save_snapshot(
            run["id"],
            {
                "release_title": "Title",
                "subtitle": "",
                "overview": "",
                "bbcode": "content",
                "markdown": "",
                "html": "",
                "warnings": [],
            },
        )
        assert repository.delete_run(run["id"]) is True
        assert repository.get_run(run["id"]) is None
        assert (
            app.state.services.database.fetch_one(
                "SELECT count(*) n FROM pipeline_items WHERE pipeline_id=?",
                (run["id"],),
            )["n"]
            == 0
        )
        assert (
            app.state.services.database.fetch_one(
                "SELECT count(*) n FROM pipeline_artifacts WHERE pipeline_id=?",
                (run["id"],),
            )["n"]
            == 0
        )
        assert (
            app.state.services.database.fetch_one(
                "SELECT count(*) n FROM pipeline_release_snapshots WHERE pipeline_id=?",
                (run["id"],),
            )["n"]
            == 0
        )
        assert repository.delete_run(run["id"]) is False
