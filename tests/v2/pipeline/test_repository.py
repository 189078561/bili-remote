from __future__ import annotations

import json
from types import SimpleNamespace

from bili_remote.database import Database
from bili_remote.file_service import FileService
from bili_remote.torrents import TorrentService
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


async def test_retry_reuses_completed_torrent_instead_of_rebuilding(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = PipelineRepository(database)
    files = FileService(settings, database)
    torrents = TorrentService(files, database)
    source = settings.download_root / "Package"
    source.mkdir(parents=True)
    (source / "episode.mkv").write_bytes(b"video-data" * 1000)
    record = torrents.create(
        {
            "source_root_key": "downloads",
            "source_relative_path": "Package",
            "output_relative_path": "",
            "filename": "Package.torrent",
            "piece_length": "16K",
            "trackers": [],
        }
    )

    runtime = SimpleNamespace(
        pipeline_repository=repository,
        services=SimpleNamespace(database=database, torrents=torrents, files=files),
    )
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    repository.update_run(
        run["id"],
        title="Package",
        state={"steps": {}, "attempt": 1, "output_relative": "Package"},
    )
    task_id = database.create_processing_task(
        project_id=None,
        task_type="torrent_build",
        input_data={},
        log_path="synthetic.log",
        idempotency_key=f"pipeline:{run['id']}:torrent:1",
    )
    database.execute(
        "UPDATE processing_tasks SET status='completed', result_json=? WHERE id=?",
        (json.dumps({"record": record}, ensure_ascii=False), task_id),
    )

    notes = await coordinator._torrent(repository.get_run(run["id"]), [{}])

    assert notes == []
    assert database.fetch_one("SELECT count(*) n FROM torrent_builds")["n"] == 1
    artifacts = repository.get_run(run["id"])["artifacts"]
    assert [item["kind"] for item in artifacts] == ["torrent"]
    assert artifacts[0]["record_id"] == record["id"]
    assert artifacts[0]["url"] == f"/api/torrents/{record['id']}/file"


async def test_new_run_uses_unique_torrent_filename_when_title_exists(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = PipelineRepository(database)
    files = FileService(settings, database)
    torrents = TorrentService(files, database)
    old_source = settings.download_root / "OldPackage"
    old_source.mkdir(parents=True)
    (old_source / "episode.mkv").write_bytes(b"old-video" * 1000)
    old_record = torrents.create(
        {
            "source_root_key": "downloads",
            "source_relative_path": "OldPackage",
            "name": "Package",
            "output_relative_path": "",
            "filename": "Package.torrent",
            "piece_length": "16K",
            "trackers": [],
        }
    )
    new_source = settings.download_root / "NewPackage"
    new_source.mkdir(parents=True)
    (new_source / "episode.mkv").write_bytes(b"new-video" * 1000)

    def enqueue(**kwargs):
        record = torrents.create(kwargs["input_data"])
        task_id = database.create_processing_task(
            project_id=None,
            task_type="torrent_build",
            input_data=kwargs["input_data"],
            log_path="synthetic.log",
            idempotency_key=kwargs["idempotency_key"],
        )
        database.execute(
            "UPDATE processing_tasks SET status='completed', result_json=? WHERE id=?",
            (json.dumps({"record": record}, ensure_ascii=False), task_id),
        )
        return {"id": task_id}, True

    runtime = SimpleNamespace(
        pipeline_repository=repository,
        services=SimpleNamespace(
            database=database,
            torrents=torrents,
            files=files,
            processing=SimpleNamespace(enqueue=enqueue),
        ),
    )
    coordinator = PipelineCoordinator(runtime)
    run = create_run(repository)
    repository.update_run(
        run["id"],
        title="Package",
        state={"steps": {}, "attempt": 0, "output_relative": "NewPackage"},
    )

    notes = await coordinator._torrent(repository.get_run(run["id"]), [{}])

    expected = f"Package-{run['id'][:8]}.torrent"
    assert notes == []
    assert old_record["output_relative_path"] == "Package.torrent"
    assert torrents.file_path(old_record["id"]).is_file()
    newest = database.fetch_one(
        "SELECT * FROM torrent_builds ORDER BY id DESC LIMIT 1"
    )
    assert newest["output_relative_path"] == expected
    assert torrents.file_path(newest["id"]).is_file()
    artifact = repository.get_run(run["id"])["artifacts"][0]
    assert artifact["record_id"] == newest["id"]


class ScreenshotHarness:
    def __init__(self, settings, database, repository, *, auto_upload, upload=None):
        self.video = settings.download_root / "video.mkv"
        self.video.parent.mkdir(parents=True, exist_ok=True)
        self.video.write_bytes(b"video-data")
        self.database = database
        self.repository = repository
        self.session = {
            "id": "session-1",
            "params": {"auto_upload": auto_upload},
            "videos": [
                {
                    "items": [
                        {"id": "shot-1", "status": "completed", "upload": upload or {}}
                    ]
                }
            ],
        }
        root = SimpleNamespace(path=settings.download_root)
        self.coordinator = PipelineCoordinator(
            SimpleNamespace(
                pipeline_repository=repository,
                services=SimpleNamespace(
                    database=self,
                    files=SimpleNamespace(root=lambda key: root),
                    screenshots=SimpleNamespace(
                        prepare_create=lambda data: {
                            "task_input": {},
                            "session_id": "session-1",
                        },
                        get_session=lambda session_id: json.loads(
                            json.dumps(self.session, ensure_ascii=False)
                        ),
                    ),
                    image_hosts=SimpleNamespace(
                        attach_to_session=lambda session: session
                    ),
                    processing=SimpleNamespace(
                        enqueue=lambda **kwargs: ({"id": 1}, True)
                    ),
                ),
            )
        )

    def get_processing_task(self, task_id):
        return {"id": task_id, "status": "completed", "result_json": "{}"}

    def get_download_naming(self, job_id):
        return {"outputs": [{"path": str(self.video)}]}

    def run(self, repository):
        run = create_run(repository)
        repository.add_items(
            run["id"],
            [
                {
                    "job_id": 7,
                    "source_url": run["source_url"],
                    "title": "Synthetic",
                    "status": "completed",
                }
            ],
        )
        return run


async def test_screenshots_skip_upload_warning_when_auto_upload_disabled(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = PipelineRepository(database)
    harness = ScreenshotHarness(
        settings, database, repository, auto_upload=False
    )
    run = harness.run(repository)

    images, notes = await harness.coordinator._screenshots(
        repository.get_run(run["id"])
    )

    assert images == []
    assert notes == []


async def test_screenshots_report_real_upload_error_when_auto_upload_enabled(settings):
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = PipelineRepository(database)
    harness = ScreenshotHarness(
        settings,
        database,
        repository,
        auto_upload=True,
        upload={"status": "failed", "error": "图床连接超时"},
    )
    run = harness.run(repository)

    _, notes = await harness.coordinator._screenshots(repository.get_run(run["id"]))

    assert notes == ["截图上传未完成：图床连接超时"]
