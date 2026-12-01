"""Rewrite tags on a private staged MP4-family download, without transcoding."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import stat
from contextlib import ExitStack
from pathlib import Path

SETTING_KEY = "download_release_group"
PLAN_KEY = "release_metadata"
_RELEASE_TAG = "Release group"
_GROUP_MAX = 48
_PLATFORM_TAGS = {"description", "comment", "synopsis"}
_XCODER = re.compile(r"Packed by Bilibili XCoder(?: v[0-9]+(?:\.[0-9]+)*)?", re.IGNORECASE)
_MUXER_TAGS = {"encoder", "major_brand", "minor_version", "compatible_brands"}
_MUXERS = {".mp4": "mp4", ".m4v": "mp4", ".m4a": "ipod"}
_TRACK_FIELDS = (
    "codec_type", "codec_name", "profile", "width", "height", "pix_fmt",
    "color_range", "color_space", "color_transfer", "color_primaries", "chroma_location",
    "sample_aspect_ratio", "sample_rate", "channels", "channel_layout",
    "disposition", "side_data_list",
)


class MetadataError(Exception):
    """A safe user-facing reason for retaining the original download."""


def supports_metadata(path: Path) -> bool:
    return path.suffix.lower() in _MUXERS


def normalize_group(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or any(
        ord(char) < 32 or 127 <= ord(char) < 160 or 0xD800 <= ord(char) <= 0xDFFF for char in value
    ):
        raise ValueError("制作组名称包含无效字符")
    group = value.strip()
    if len(group) > _GROUP_MAX:
        raise ValueError(f"制作组名称最多 {_GROUP_MAX} 个字符")
    return group


def snapshot_plan(plan: dict | None, group: str | None) -> dict:
    """Preserve source-mode naming while adding a job-local settings snapshot."""
    result = dict(plan) if plan is not None else {"preserve_source_name": True}
    result[PLAN_KEY] = {"group": normalize_group(group)}
    return result


async def _run(command, args, fds, timeout, *, capture=False):
    try:
        process = await asyncio.create_subprocess_exec(
            *command, *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            pass_fds=fds,
        )
    except OSError as error:
        raise MetadataError("无法启动媒体封装工具") from error
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise MetadataError("媒体封装工具超时") from error
    if process.returncode:
        raise MetadataError("媒体封装工具处理失败")
    return stdout


def _fd_path(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


async def _probe(settings, fd):
    raw = await _run(
        settings.ffprobe_command,
        ["-v", "error", "-of", "json", "-show_format", "-show_streams",
         "-show_chapters", _fd_path(fd)],
        (fd,), 30, capture=True,
    )
    try:
        data = json.loads(raw)
        if not data.get("streams") or "mp4" not in data["format"]["format_name"].split(","):
            raise ValueError
        return data
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise MetadataError("无法确认 MP4 封装和媒体轨道") from error


def _tags(payload):
    return payload["format"].get("tags") or {}


def _tag_changes(tags, group):
    removed = {name for name, value in tags.items()
               if name.casefold() in _PLATFORM_TAGS and _XCODER.fullmatch(str(value).strip())}
    group_keys = {name for name in tags if name.casefold() == _RELEASE_TAG.casefold()}
    write_group = bool(group and (group_keys != {_RELEASE_TAG} or tags.get(_RELEASE_TAG) != group))
    replaced = (group_keys - {_RELEASE_TAG}) if write_group else set()
    changes = [f"{name}=" for name in sorted(removed | replaced)]
    if write_group:
        changes.append(f"{_RELEASE_TAG}={group}")
    expected = {name: value for name, value in tags.items() if name not in removed | replaced}
    if write_group:
        expected[_RELEASE_TAG] = group
    return changes, expected, removed | replaced


def _tag_view(tags, ignored):
    return {name.casefold(): value for name, value in tags.items() if name.casefold() not in ignored}


def _chapters(payload):
    return [tuple(entry.get(key) for key in ("start_time", "end_time", "tags"))
            for entry in payload.get("chapters", [])]


def _compatible(before, after, expected, removed):
    old_streams, new_streams = before["streams"], after["streams"]
    if len(old_streams) != len(new_streams):
        return False
    for old, new in zip(old_streams, new_streams):
        if any(old.get(key) != new.get(key) for key in _TRACK_FIELDS):
            return False
        old_tags = _tag_view(old.get("tags", {}), _MUXER_TAGS)
        new_tags = _tag_view(new.get("tags", {}), _MUXER_TAGS)
        if any(new_tags.get(key) != value for key, value in old_tags.items()):
            return False
    for key in ("start_time", "duration"):
        try:
            if abs(float(before["format"][key]) - float(after["format"][key])) > .05:
                return False
        except (TypeError, ValueError, KeyError):
            if before["format"].get(key) != after["format"].get(key):
                return False
    if _chapters(before) != _chapters(after):
        return False
    actual = _tags(after)
    folded = _tag_view(actual, _MUXER_TAGS)
    if any(folded.get(key) != value for key, value in _tag_view(expected, _MUXER_TAGS).items()):
        return False
    return all(key not in actual for key in removed - expected.keys()) and (
        _RELEASE_TAG not in expected or actual.get(_RELEASE_TAG) == expected[_RELEASE_TAG]
    )


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


async def _sync_file(fd):
    sync = asyncio.create_task(asyncio.to_thread(os.fsync, fd))
    try:
        await asyncio.shield(sync)
    except asyncio.CancelledError:
        # Keep the descriptor owned until the writeback thread is done.
        await asyncio.gather(sync, return_exceptions=True)
        raise


async def rewrite_staged_metadata(settings, directory_fd: int, name: str, group: str) -> None:
    """Only replace the staged inode after checking the original and the candidate.

    The caller pins a real directory below the job's private staging root. Nothing
    is written on a no-op, and an interrupted or invalid remux leaves the source intact.
    """
    if Path(name).name != name or name in {"", ".", ".."}:
        raise MetadataError("媒体封装文件名无效")
    group = normalize_group(group)
    muxer = _MUXERS.get(Path(name).suffix.lower())
    if not muxer:
        raise MetadataError("此封装格式暂不支持写入元数据")
    temp = f".br-release-{secrets.token_hex(12)}.tmp"
    with ExitStack() as stack:
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        stack.callback(os.close, src)
        original = os.fstat(src)
        if not stat.S_ISREG(original.st_mode):
            raise MetadataError("只能处理普通媒体文件")
        before = await _probe(settings, src)
        changes, expected, removed = _tag_changes(_tags(before), group)
        if not changes:
            return
        dst = os.open(temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        stack.callback(os.close, dst)

        def unlink_candidate():
            try:
                entry = os.stat(temp, dir_fd=directory_fd, follow_symlinks=False)
                if (entry.st_dev, entry.st_ino) == _identity(os.fstat(dst))[:2]:
                    os.unlink(temp, dir_fd=directory_fd)
            except FileNotFoundError:
                pass

        stack.callback(unlink_candidate)
        args = ["-nostdin", "-v", "error", "-y", "-i", _fd_path(src),
                "-map", "0", "-c", "copy", "-map_metadata", "0", "-map_chapters", "0",
                "-movflags", "+use_metadata_tags"]
        for change in changes:
            args.extend(["-metadata", change])
        args.extend(["-f", muxer, _fd_path(dst)])
        await _run(settings.ffmpeg_command, args, (src, dst), max(300, original.st_size / (1024 * 1024) + 60))
        if not _compatible(before, await _probe(settings, dst), expected, removed):
            raise MetadataError("封装校验未通过（轨道、时长或标签不一致）")
        os.fchmod(dst, stat.S_IMODE(original.st_mode) & 0o777)
        await _sync_file(dst)
        if _identity(os.stat(name, dir_fd=directory_fd, follow_symlinks=False)) != _identity(original):
            raise MetadataError("原始下载在封装期间有变化")
        if _identity(os.stat(temp, dir_fd=directory_fd, follow_symlinks=False)) != _identity(os.fstat(dst)):
            raise MetadataError("待发布的媒体文件在封装期间有变化")
        os.replace(temp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
