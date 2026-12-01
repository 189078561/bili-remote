import asyncio
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from bili_remote.v2.download.finalize import cleanup_staging, finalize_download, staging_directory
from bili_remote.v2.download.release_metadata import normalize_group, snapshot_plan

MARKER = "Packed by Bilibili XCoder v2.0.2"
REQUIRES_FFMPEG = pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg tools required"
)


def generate_video(path, clock="5", description=MARKER):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=s=96x64:d=1:r={clock}",
         "-f", "lavfi", "-i", "sine=d=1", "-c:v", "libx264", "-c:a", "aac", "-shortest",
         "-metadata", f"description={description}", "-metadata", "comment=Existing commentary", str(path)],
        check=True,
    )


def tags(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_entries", "format_tags", str(path),
    ]))["format"].get("tags", {})


def stream_hashes(path):
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0", "-c", "copy", "-f", "streamhash", "-",
    ])


def make_stage(settings, job_id=1):
    root = settings.download_root
    root.mkdir(parents=True, exist_ok=True)
    return root, staging_directory(root, job_id)


def finish(settings, root, stage, source, plan, job_id=1):
    outputs, links = asyncio.run(finalize_download(settings, root, stage, job_id, plan, [str(source)], {}, {}))
    assert len(outputs) == 1
    cleanup_staging(stage, links)
    assert not list(stage.glob(".br-release-*"))
    return outputs[0]


@REQUIRES_FFMPEG
def test_independent_tag_is_persistent_and_media_streams_are_unchanged(settings):
    root, stage = make_stage(settings)
    source = stage / "原名.mp4"
    generate_video(source)
    before = stream_hashes(source)
    sidecar = source.with_suffix(".zh.srt")
    sidecar.write_text("subtitle", encoding="utf-8")
    record = finish(settings, root, stage, source, snapshot_plan(None, "  HDVWEB  "))
    output = Path(record["path"])
    assert output == root / source.name
    assert record["warning"] is None
    assert stream_hashes(output) == before
    assert tags(output).get("Release group") == "HDVWEB"
    assert "description" not in tags(output)
    assert tags(output)["comment"] == "Existing commentary"
    assert output.with_suffix(".zh.srt").read_text(encoding="utf-8") == "subtitle"
    if shutil.which("mediainfo"):
        report = subprocess.check_output(["mediainfo", "--Output=Text", str(output)], text=True)
        assert any(line.startswith("Release group ") and line.endswith(": HDVWEB") for line in report.splitlines())
        assert MARKER not in report


@REQUIRES_FFMPEG
@pytest.mark.parametrize(("has_snapshot", "description"), [(True, MARKER), (False, MARKER), (True, "Original synopsis")])
def test_blank_group_leaves_unknown_tags_and_legacy_jobs_unchanged(settings, has_snapshot, description):
    root, stage = make_stage(settings)
    source = stage / "episode.mp4"
    generate_video(source, description=description)
    inode = source.stat().st_ino
    plan = snapshot_plan(None, "") if has_snapshot else {"preserve_source_name": True}
    record = finish(settings, root, stage, source, plan)
    output = root / source.name
    assert record["warning"] is None
    assert "Release group" not in tags(output)
    if has_snapshot and description == MARKER:
        assert output.stat().st_ino != inode
        assert not tags(output).get("description")
    else:
        assert output.stat().st_ino == inode
        assert tags(output)["description"] == description


@REQUIRES_FFMPEG
def test_remux_failure_preserves_original_file_and_warns(settings):
    root, stage = make_stage(settings)
    source = stage / "episode.mp4"
    generate_video(source)
    original = source.read_bytes()
    broken = replace(settings, ffmpeg_command=("invalid-ffmpeg-for-test",))
    record = finish(broken, root, stage, source, snapshot_plan(None, "HDVWEB"))
    assert "已保留原始下载" in record["warning"]
    assert (root / source.name).read_bytes() == original


def test_group_snapshot_preserves_existing_naming_and_validates_label():
    plan = {"title": "Resource", "number": 3}
    assert snapshot_plan(plan, "组<&>") == {**plan, "release_metadata": {"group": "组<&>"}}
    assert "release_metadata" not in plan
    for value in ("fake\nComment", "\u007f", "x" * 49, True):
        with pytest.raises(ValueError, match="制作组名称"):
            normalize_group(value)


@REQUIRES_FFMPEG
def test_worker_runs_postprocessing_for_source_naming_jobs(settings, monkeypatch):
    from bili_remote.web import create_app

    services = create_app(settings).state.services
    db = services.database
    db.initialize()
    db.update_settings({"download_release_group": "HDVWEB"})
    job_id = db.create_job(source_url="https://www.bilibili.com/video/BV1xx411c7mD", kind="manual",
                           output_template="test/%(title)s.%(ext)s", output_dir="")
    db.update_settings({"download_release_group": "NEXTGROUP"})

    async def download(job, stage, log_path, update):
        assert stage == settings.download_root / f".bili-remote-job-{job_id}"
        folder = stage / "test"
        folder.mkdir()
        file = folder / "原文件名.mp4"
        generate_video(file)
        generate_video(folder / "第二个文件.mp4")
        services.runner.completion_paths[job_id] = [str(file), str(folder / "第二个文件.mp4")]
        return str(file)

    monkeypatch.setattr(services.runner, "download", download)
    settings.download_root.mkdir(parents=True, exist_ok=True)
    asyncio.run(services.manager._execute_download(db.get_job(job_id)))
    job = db.get_job(job_id)
    assert job["status"] == "completed" and job["error"] is None
    assert job["result_path"] == str(settings.download_root / "test" / "第二个文件.mp4")
    for output in db.get_download_naming(job_id)["outputs"]:
        assert tags(output["path"])["Release group"] == "HDVWEB"
        assert "description" not in tags(output["path"])
