from __future__ import annotations

from types import SimpleNamespace

from bili_remote.database import Database
from bili_remote.v2.pipeline.coordinator import PipelineCoordinator
from bili_remote.v2.pipeline.repository import PipelineRepository


def build_runtime(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = PipelineRepository(database)
    runtime = SimpleNamespace(
        pipeline_repository=repository,
        services=SimpleNamespace(database=database),
    )
    return runtime, repository, database


def create_run(repository, url="https://www.bilibili.com/video/BV1xx411c7mD"):
    run, created = repository.create_run(
        source_url=url, active_key=url, api_mode="web", scope="auto"
    )
    assert created
    repository.update_run(
        run["id"], state={"steps": {}, "attempt": 0, "owner": "owner"}
    )
    return run


def add_job(database, status, suffix):
    job_id = database.create_job(
        kind="manual",
        source_url=f"https://www.bilibili.com/video/BV1xx411c7m{suffix}",
        title=f"Synthetic {suffix}",
        format_selector="best",
        output_template="%(title)s.%(ext)s",
        output_dir="",
    )
    database.update_job(job_id, status=status, error=None if status == "completed" else "synthetic")
    return job_id


def test_active_run_is_reused_and_survives_repository_restart(settings):
    _, repository, _ = build_runtime(settings)
    url = "https://www.bilibili.com/bangumi/play/ss123"
    run, created = repository.create_run(
        source_url=url, active_key=url, api_mode="web", scope="auto"
    )
    assert created
    again, duplicate = repository.create_run(
        source_url=url, active_key=url, api_mode="web", scope="auto"
    )
    assert duplicate is False and again["id"] == run["id"]
    repository.update_run(run["id"], status="downloading", stage="download")

    restarted = PipelineRepository(Database(settings.database_path))
    active = restarted.active_runs()
    assert [item["id"] for item in active] == [run["id"]]
    assert active[0]["status"] == "downloading"


def test_publish_snapshot_is_immutable_after_first_write(settings):
    _, repository, _ = build_runtime(settings)
    run = create_run(repository)
    first = repository.save_snapshot(
        run["id"],
        {
            "release_title": "First",
            "subtitle": "Sub",
            "overview": "Overview",
            "bbcode": "first-content",
            "warnings": [],
        },
    )
    second = repository.save_snapshot(
        run["id"],
        {
            "release_title": "Second",
            "subtitle": "Changed",
            "overview": "Changed",
            "bbcode": "second-content",
            "warnings": ["changed"],
        },
    )
    assert first["release_title"] == "First"
    assert second["release_title"] == "First"
    assert second["bbcode"] == "first-content"
    assert second["warnings"] == []


async def test_all_completed_items_advance_to_finalizing_and_repeat_is_idempotent(settings):
    runtime, repository, database = build_runtime(settings)
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    jobs = [
        add_job(database, "completed", "a"),
        add_job(database, "completed", "b"),
    ]
    repository.add_items(
        run["id"],
        [
            {"job_id": job, "source_url": run["source_url"], "title": f"Item {index}", "status": "queued"}
            for index, job in enumerate(jobs)
        ],
    )

    await coordinator._poll_downloads(repository.get_run(run["id"]))
    first = repository.get_run(run["id"])
    assert first["status"] == "finalizing"
    assert {item["status"] for item in first["items"]} == {"completed"}

    await coordinator._poll_downloads(repository.get_run(run["id"]))
    second = repository.get_run(run["id"])
    assert second["status"] == "finalizing"
    assert len(second["items"]) == 2


async def test_one_failed_item_does_not_hide_completed_items(settings):
    runtime, repository, database = build_runtime(settings)
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    completed = add_job(database, "completed", "a")
    failed = add_job(database, "failed", "b")
    repository.add_items(
        run["id"],
        [
            {"job_id": completed, "source_url": run["source_url"], "title": "Done", "status": "queued"},
            {"job_id": failed, "source_url": run["source_url"], "title": "Failed", "status": "queued"},
        ],
    )

    await coordinator._poll_downloads(repository.get_run(run["id"]))
    result = repository.get_run(run["id"])
    assert result["status"] == "needs_action"
    assert result["stage"] == "download"
    statuses = {item["title"]: item["status"] for item in result["items"]}
    assert statuses == {"Done": "completed", "Failed": "failed"}
    assert "1 个条目下载失败" in result["error"]


def test_auto_scope_uses_source_url_not_playlist_flag(settings):
    runtime, _, _ = build_runtime(settings)
    coordinator = PipelineCoordinator(runtime)
    episodes = [
        {"id": "1", "group": "正片", "title": "P1"},
        {"id": "2", "group": "正片", "title": "P2"},
    ]
    resolved = SimpleNamespace(
        episodes=episodes, is_playlist=True, default_episode_id=None
    )
    # A playlist flag from yt-dlp must not turn a multi-P video into a whole season.
    assert (
        len(
            coordinator._select_episodes(
                resolved, "auto", "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
            )
        )
        == 1
    )
    assert (
        len(
            coordinator._select_episodes(
                resolved, "auto", "https://www.bilibili.com/bangumi/play/ss123"
            )
        )
        == 2
    )
    assert (
        len(
            coordinator._select_episodes(
                resolved, "auto", "https://www.bilibili.com/bangumi/play/ep123"
            )
        )
        == 1
    )
    assert len(coordinator._select_episodes(resolved, "season")) == 2


async def test_late_failure_does_not_reopen_cancelled_run(settings):
    runtime, repository, _ = build_runtime(settings)
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    repository.update_run(run["id"], status="cancelled", finished_at="2026-12-05T00:00:00+00:00")

    coordinator._mark_needs_action(run["id"], "metadata", "late failure")
    coordinator._mark_failed(run["id"], "late exception")

    result = repository.get_run(run["id"])
    assert result["status"] == "cancelled"
    assert coordinator._may_continue(run["id"]) is False


async def test_retry_after_resolve_failure_restarts_at_resolve(settings):
    runtime, repository, _ = build_runtime(settings)
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    repository.update_run(
        run["id"],
        status="needs_action",
        stage="resolve",
        error="解析失败",
        state={"steps": {step: "pending" for step in ("metadata", "screenshots", "report", "torrent", "snapshot")}, "attempt": 0},
    )

    retried = await coordinator.retry(run["id"])

    assert retried["status"] == "queued"
    assert retried["stage"] == "resolve"
    assert retried["error"] is None
    assert retried["state"]["attempt"] == 1
