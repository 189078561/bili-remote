"""Durable orchestration for one-click Bilibili sharing.

The coordinator owns no download or media worker. It projects the existing
``jobs`` and ``processing_tasks`` queues into a single pipeline and advances
one stage at a time so a restart can resume from durable state.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ...downloader import create_job_log_path
from ...validation import ValidationError, canonicalize_bilibili_url, render_episode_template
from ..download.naming import (
    NameOptions,
    batch_download_plans,
    download_plan,
    episode_facts,
    url_facts,
)
from ..naming.errors import NamingError
from ..subtitle.renderer import SubtitleService
from ..workbench.publishing import PublishingService
from ..workbench.release_title import ReleaseTitleBuilder

logger = logging.getLogger(__name__)

STEPS = ("metadata", "screenshots", "report", "torrent", "snapshot")
ACTIVE_STATUSES = {"queued", "parsing", "downloading", "finalizing", "needs_action"}
TERMINAL_JOB_STATUSES = {"completed", "failed", "cancelled", "auth_required"}


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _safe_name(value: str, fallback: str = "Bilibili") -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(value or "")).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:160] or fallback


def _field(value: Any) -> Any:
    return value.get("value") if isinstance(value, dict) else value


def _manual_title(value: str) -> dict[str, Any]:
    return {
        "value": value,
        "source": "bilibili",
        "source_ref": None,
        "manual": True,
        "confirmed": True,
        "confidence": None,
        "updated_at": _now(),
    }


class PipelineCoordinator:
    def __init__(self, runtime) -> None:
        self.runtime = runtime
        self.services = runtime.services
        self.repository = runtime.pipeline_repository
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._inflight: set[str] = set()
        self._run_locks: dict[str, asyncio.Lock] = {}

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._worker and not self._worker.done():
            return
        self._stop.clear()
        self._worker = asyncio.create_task(self._loop(), name="pipeline-coordinator")
        self._wake.set()

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker:
            try:
                await asyncio.wait_for(self._worker, timeout=15)
            except TimeoutError:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._wake.clear()
                for run in self.repository.active_runs():
                    identifier = run["id"]
                    if identifier in self._inflight:
                        continue
                    self._inflight.add(identifier)
                    asyncio.create_task(
                        self._guarded_advance(identifier),
                        name=f"pipeline-run-{identifier[:8]}",
                    )
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=3.0)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("pipeline coordinator tick failed")
                await asyncio.sleep(2)

    async def _guarded_advance(self, identifier: str) -> None:
        lock = self._run_locks.setdefault(identifier, asyncio.Lock())
        try:
            async with lock:
                run = self.repository.get_run(identifier)
                if not run or run["status"] not in ACTIVE_STATUSES:
                    return
                await self._advance(run)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("pipeline run %s failed", identifier)
            self._mark_failed(identifier, str(exc) or exc.__class__.__name__)
        finally:
            self._inflight.discard(identifier)
            if identifier not in {
                run["id"] for run in self.repository.active_runs()
            }:
                self._run_locks.pop(identifier, None)

    # ---------------------------------------------------------------- entrypoints
    async def create(
        self, url: str, *, api_mode: str = "auto", scope: str = "auto", owner: str = ""
    ) -> tuple[dict[str, Any], bool]:
        candidate = str(url or "").strip()
        if re.match(r"^b23\.tv/", candidate, re.I):
            candidate = f"https://{candidate}"
        if not re.match(r"https?://", candidate, re.I):
            found = re.search(r"https?://[^\s<>\"']+", candidate, re.I)
            if found:
                candidate = found.group(0)
            else:
                identifier = re.search(
                    r"\b(BV[0-9A-Za-z]{10}|av[0-9]{1,20}|ep[0-9]{1,20}|ss[0-9]{1,20})\b",
                    candidate,
                    re.I,
                )
                if not identifier:
                    raise NamingError("invalid_url", "没有识别到 B 站链接", status=422)
                value = identifier.group(1)
                candidate = (
                    f"https://www.bilibili.com/bangumi/play/{value}"
                    if value.lower().startswith(("ep", "ss"))
                    else f"https://www.bilibili.com/video/{value}"
                )
        try:
            canonical = await canonicalize_bilibili_url(candidate)
        except ValidationError as exc:
            raise NamingError("invalid_url", str(exc), status=422) from exc
        settings = self.services.database.get_settings()
        if api_mode == "auto":
            configured = str(settings.get("pipeline_default_api_mode") or "auto")
            if configured in {"web", "tv"}:
                api_mode = configured
            else:
                api_mode = "tv" if self.services.bili.status().get("tv_logged_in") else "web"
        if api_mode not in {"web", "tv"}:
            api_mode = "web"
        if scope == "auto":
            configured_scope = str(settings.get("pipeline_default_scope") or "auto")
            if configured_scope in {"current", "season"}:
                scope = configured_scope
        if scope not in {"auto", "current", "season"}:
            scope = "auto"
        run, created = self.repository.create_run(
            source_url=canonical,
            active_key=canonical,
            api_mode=api_mode,
            scope=scope,
        )
        if created:
            self.repository.update_run(
                run["id"],
                state={"steps": {step: "pending" for step in STEPS}, "attempt": 0, "owner": owner},
            )
            self.wake()
        return self.repository.get_run(run["id"]) or run, created

    async def retry(self, identifier: str) -> dict[str, Any]:
        run = self.repository.get_run(identifier)
        if not run:
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        if run["status"] not in {"needs_action", "failed"}:
            raise NamingError("pipeline_not_retryable", "当前流水线不能重试", status=409)
        state = dict(run.get("state") or {})
        state["attempt"] = int(state.get("attempt") or 0) + 1
        state["error"] = None
        failed_items = [item for item in run["items"] if item["status"] == "failed"]
        if not run["items"]:
            state["steps"] = {step: "pending" for step in STEPS}
            self.repository.update_run(
                identifier,
                status="queued",
                stage="resolve",
                error=None,
                finished_at=None,
                state=state,
            )
        elif failed_items:
            for item in failed_items:
                if item.get("job_id"):
                    self._retry_job(int(item["job_id"]))
                self.repository.update_item(item["id"], status="queued", error=None)
            self.repository.update_run(
                identifier,
                status="downloading",
                stage="download",
                error=None,
                finished_at=None,
                state=state,
            )
            self.services.manager.wake()
        else:
            self.repository.update_run(
                identifier,
                status="finalizing",
                error=None,
                finished_at=None,
                state=state,
            )
        self.wake()
        return self.repository.get_run(identifier) or run

    async def cancel(self, identifier: str) -> dict[str, Any]:
        run = self.repository.get_run(identifier)
        if not run:
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        if run["status"] in {"ready", "cancelled"}:
            return run
        for item in run["items"]:
            if item.get("job_id"):
                await self._cancel_job(int(item["job_id"]))
            self.repository.update_item(item["id"], status="cancelled", error="流水线已取消")
        self._cancel_tasks(identifier)
        self.repository.update_run(
            identifier,
            status="cancelled",
            error=None,
            finished_at=_now(),
            stage=run["stage"],
        )
        return self.repository.get_run(identifier) or run

    async def delete(self, identifier: str) -> dict[str, Any]:
        run = self.repository.get_run(identifier)
        if not run:
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        for item in run["items"]:
            if item.get("job_id"):
                try:
                    await self._cancel_job(int(item["job_id"]))
                except Exception:
                    logger.warning(
                        "pipeline delete could not cancel job %s", item["job_id"],
                        exc_info=True,
                    )
        self._cancel_tasks(identifier)
        removed = self.repository.delete_run(identifier)
        return {
            "ok": removed,
            "id": identifier,
            "title": run.get("title") or "",
            "status": run.get("status") or "",
        }

    # ---------------------------------------------------------------- state machine
    async def _advance(self, run: dict[str, Any]) -> None:
        status = run["status"]
        if status in {"queued", "parsing"}:
            await self._resolve(run)
            return
        if status == "downloading":
            await self._poll_downloads(run)
            return
        if status == "finalizing":
            await self._finalize(run)

    async def _resolve(self, run: dict[str, Any]) -> None:
        self.repository.update_run(run["id"], status="parsing", stage="resolve", started_at=run.get("started_at") or _now())
        try:
            resolved = await self.services.runner.resolve(run["source_url"], run["api_mode"])
        except Exception as exc:
            self._mark_needs_action(run["id"], "resolve", str(exc) or "解析失败")
            return
        episodes = list(resolved.episodes or [])
        scope = run["scope"]
        selected = self._select_episodes(resolved, scope, run["source_url"])
        state = dict(run.get("state") or {})
        state["scope"] = scope
        state["resolved_title"] = resolved.title
        state["uploader"] = resolved.uploader
        state["duration"] = resolved.duration
        state["warning"] = resolved.warning
        state["episodes"] = len(episodes)
        state["selected"] = len(selected)
        if not selected:
            selected = [
                {
                    "id": url_facts(run["source_url"]).identifier or "",
                    "title": resolved.title,
                    "url": run["source_url"],
                    "index": 1,
                    "group_index": 1,
                }
            ]
        try:
            job_ids, output_dir, output_relative = self._create_downloads(run, resolved, selected, scope)
        except Exception as exc:
            self._mark_needs_action(run["id"], "resolve", str(exc) or "创建下载任务失败")
            return
        items = []
        for episode, job_id in zip(selected, job_ids, strict=True):
            items.append(
                {
                    "job_id": job_id,
                    "source_url": episode.get("url") or run["source_url"],
                    "episode_id": str(episode.get("id") or "") or None,
                    "bvid": episode.get("bvid"),
                    "season_id": episode.get("season_id"),
                    "ep_id": episode.get("ep_id") or (str(episode.get("id")) if str(episode.get("group") or "") == "正片" else None),
                    "cid": episode.get("cid"),
                    "page": episode.get("page"),
                    "title": episode.get("title") or resolved.title,
                    "status": "queued",
                }
            )
        self.repository.add_items(run["id"], items)
        state["output_relative"] = output_relative
        state["steps"] = {step: "pending" for step in STEPS}
        self.repository.update_run(
            run["id"],
            title=resolved.title,
            cover_url=getattr(resolved, "cover_url", "") or "",
            status="downloading",
            stage="download",
            output_dir=output_dir,
            error=None,
            state=state,
            warnings=[resolved.warning] if resolved.warning else [],
        )
        self.services.manager.wake()
        self.wake()

    def _select_episodes(
        self, resolved, scope: str, source_url: str = ""
    ) -> list[dict[str, Any]]:
        episodes = [item for item in (resolved.episodes or []) if isinstance(item, dict)]
        if not episodes:
            return []
        if scope == "auto":
            positive = [item for item in episodes if str(item.get("group") or "正片") == "正片"]
            season_link = bool(
                re.fullmatch(r"/bangumi/play/ss\d+/?", urlsplit(source_url).path, re.I)
            )
            scope = "season" if season_link and len(positive) > 1 else "current"
        if scope == "season":
            selected = [item for item in episodes if str(item.get("group") or "正片") == "正片"]
            return selected[:600] or episodes[:600]
        default_id = str(resolved.default_episode_id or "")
        if default_id:
            for item in episodes:
                if str(item.get("id")) == default_id:
                    return [item]
        positive = [item for item in episodes if str(item.get("group") or "正片") == "正片"]
        return (positive or episodes)[:1]

    def _create_downloads(self, run, resolved, selected, scope):
        settings = self.services.database.get_settings()
        output_relative = str(Path("Bili Remote") / run["id"][:10])
        output_dir = self.services.files.resolve_new_job_output(output_relative)
        playlist = len(selected) > 1
        template = settings.get(
            "playlist_output_template" if playlist else "single_output_template", ""
        )
        if not template:
            raise NamingError("missing_output_template", "缺少默认下载命名模板")
        options = NameOptions(mode="smart")
        plans: list[dict[str, Any] | None]
        if len(selected) > 1:
            facts = episode_facts(resolved.episodes)
            plans, _ = batch_download_plans(
                resolved.title,
                [facts[str(item["id"])] for item in selected if str(item.get("id")) in facts],
                options,
            )
            if len(plans) != len(selected):
                plans = [None] * len(selected)
        else:
            item = selected[0]
            facts = url_facts(item.get("url") or run["source_url"])
            chapter = item.get("chapter_title") or getattr(resolved, "naming_chapter", None)
            if chapter:
                facts.chapter = chapter
            part = item.get("index") or getattr(resolved, "naming_part", None)
            if part and not facts.number:
                facts.number_kind, facts.number = "part", int(part)
            plans = [download_plan(resolved.title, facts, options)]
        jobs = []
        for index, (episode, plan) in enumerate(zip(selected, plans, strict=True)):
            episode_title = str(episode.get("title") or resolved.title)
            job_template = (
                render_episode_template(
                    template,
                    season_title=resolved.title,
                    index=int(episode.get("group_index") or episode.get("index") or index + 1),
                    title=episode_title,
                    episode_id=str(episode.get("id") or index + 1),
                )
                if len(selected) > 1
                else template
            )
            jobs.append(
                {
                    "source_url": episode.get("url") or run["source_url"],
                    "kind": "manual",
                    "api_mode": run["api_mode"],
                    "format_selector": "bv*+ba/b",
                    "all_parts": False,
                    "output_template": job_template,
                    "output_dir": output_dir,
                    "naming_plan": plan,
                    "title": episode_title,
                    "uploader": resolved.uploader,
                    "log_path": str(create_job_log_path(self.services.settings)),
                }
            )
        return self.services.database.create_jobs(jobs), output_dir, output_relative

    async def _poll_downloads(self, run: dict[str, Any]) -> None:
        items = run["items"]
        if not items:
            self._mark_needs_action(run["id"], "download", "没有可下载的条目")
            return
        changed = False
        for item in items:
            if item["status"] in {"completed", "failed", "cancelled"}:
                continue
            job = self.services.database.get_job(int(item["job_id"])) if item.get("job_id") else None
            if not job:
                self.repository.update_item(item["id"], status="failed", error="下载任务不存在")
                changed = True
                continue
            if job["status"] == "completed":
                self.repository.update_item(item["id"], status="completed", error=None)
                changed = True
            elif job["status"] in {"failed", "cancelled", "auth_required"}:
                self.repository.update_item(
                    item["id"],
                    status="failed",
                    error=job.get("error") or f"下载{job['status']}",
                )
                changed = True
        current = self.repository.get_run(run["id"]) or run
        items = current["items"]
        if all(item["status"] == "completed" for item in items):
            self.repository.update_run(
                run["id"],
                status="finalizing",
                stage="finalizing",
                error=None,
            )
            self.wake()
            return
        if all(item["status"] in {"completed", "failed", "cancelled"} for item in items):
            failed = sum(item["status"] != "completed" for item in items)
            self.repository.update_run(
                run["id"],
                status="needs_action",
                stage="download",
                error=f"{failed} 个条目下载失败，可重试",
            )
            return
        if changed:
            self.repository.update_run(run["id"], stage="download")

    async def _finalize(self, run: dict[str, Any]) -> None:
        state = dict(run.get("state") or {})
        steps = dict(state.get("steps") or {})
        warnings: list[str] = list(run.get("warnings") or [])
        contexts: list[dict[str, Any]] = []
        try:
            contexts = await self._metadata(run)
            steps["metadata"] = "done"
        except Exception as exc:
            self._mark_needs_action(run["id"], "metadata", str(exc) or "资料匹配失败")
            return
        if not self._may_continue(run["id"]):
            return
        images: list[dict[str, Any]] = []
        try:
            if steps.get("screenshots") != "done":
                images, notes = await self._screenshots(run)
                if not self._may_continue(run["id"]):
                    return
                warnings.extend(notes)
                steps["screenshots"] = "done"
                state["steps"] = steps
                self.repository.update_run(run["id"], state=state, warnings=warnings)
                run = self.repository.get_run(run["id"]) or run
            else:
                images = self._artifact_images(run)
            report_texts: list[str] = []
            if steps.get("report") != "done":
                report_texts, notes = await self._report(run)
                if not self._may_continue(run["id"]):
                    return
                warnings.extend(notes)
                steps["report"] = "done"
                state["steps"] = steps
                self.repository.update_run(run["id"], state=state, warnings=warnings)
                run = self.repository.get_run(run["id"]) or run
            else:
                report_texts = self._report_texts(run)
            if steps.get("torrent") != "done":
                notes = await self._torrent(run, contexts)
                if not self._may_continue(run["id"]):
                    return
                warnings.extend(notes)
                steps["torrent"] = "done"
                state["steps"] = steps
                self.repository.update_run(run["id"], state=state, warnings=warnings)
            snapshot = await self._snapshot(run, contexts, images, report_texts, warnings)
            if not self._may_continue(run["id"]):
                return
            self.repository.save_snapshot(run["id"], snapshot)
            steps["snapshot"] = "done"
            state["steps"] = steps
            state["error"] = None
            self.repository.update_run(
                run["id"],
                status="ready",
                stage="ready",
                error=None,
                finished_at=_now(),
                state=state,
                warnings=warnings,
            )
        except Exception as exc:
            self._mark_needs_action(run["id"], run.get("stage") or "finalizing", str(exc) or "自动制作失败")

    async def _metadata(self, run: dict[str, Any]) -> list[dict[str, Any]]:
        contexts = []
        for item in run["items"]:
            if item["status"] != "completed" or not item.get("job_id"):
                continue
            try:
                result = await self.runtime.download_context("pipeline", int(item["job_id"]))
                context = result["context"]
            except Exception as exc:
                context = self._fallback_context(run, item, str(exc))
            if not _field(context.get("selected_title")):
                context["selected_title"] = _manual_title(run.get("title") or item["title"])
            if not context.get("identity"):
                context.setdefault("warnings", []).append(
                    {"code": "metadata_pending", "message": "资料未匹配，已使用 B 站标题继续"}
                )
            contexts.append(context)
        if not contexts:
            raise NamingError("pipeline_no_completed", "没有可制作的已完成文件")
        return contexts

    def _fallback_context(self, run, item, warning: str) -> dict[str, Any]:
        media_type = "anime" if int((run.get("state") or {}).get("selected") or 0) > 1 else "movie"
        return {
            "schema_version": 1,
            "context_id": secrets.token_urlsafe(12),
            "revision": 0,
            "resources": [],
            "origins": [],
            "identity": None,
            "identity_candidates": [],
            "titles": [],
            "selected_title": _manual_title(run.get("title") or item.get("title") or "Bilibili"),
            "metadata": {},
            "episode": {"scope": "season" if media_type == "anime" else "movie"},
            "episode_mappings": [],
            "files": [],
            "effective_rules": {
                "naming_rule": {
                    "template_id": media_type,
                    "source": "WEB-DL",
                    "group": "",
                }
            },
            "warnings": [{"code": "metadata_pending", "message": warning[:300]}],
            "conflicts": [],
        }

    def _videos(self, run) -> list[dict[str, Any]]:
        root = self.services.files.root("downloads").path.resolve()
        seen, result = set(), []
        for item in run["items"]:
            if item["status"] != "completed" or not item.get("job_id"):
                continue
            job_id = int(item["job_id"])
            naming = self.services.database.get_download_naming(job_id)
            paths = [entry.get("path") for entry in (naming or {}).get("outputs", [])]
            if not paths:
                job = self.services.database.get_job(job_id)
                paths = [job.get("result_path")] if job and job.get("result_path") else []
            for value in paths:
                if not value:
                    continue
                path = Path(value)
                try:
                    relative = path.resolve().relative_to(root).as_posix()
                except ValueError:
                    continue
                if not path.is_file() or relative in seen:
                    continue
                seen.add(relative)
                result.append({"root_key": "downloads", "relative_path": relative})
        return result

    async def _screenshots(self, run) -> tuple[list[dict[str, Any]], list[str]]:
        videos = self._videos(run)
        if not videos:
            return [], ["没有可用于截图的下载文件"]
        prepared = self.services.screenshots.prepare_create(
            {"output_mode": "single", "sources": videos[:6]}
        )
        task, _ = self.services.processing.enqueue(
            project_id=None,
            task_type="screenshot",
            input_data=prepared["task_input"],
            idempotency_key=self._key(run, "screenshots"),
        )
        finished = await self._wait_task(int(task["id"]))
        session = self.services.screenshots.get_session(prepared["session_id"])
        image_hosts = getattr(self.services, "image_hosts", None)
        if image_hosts is not None:
            session = image_hosts.attach_to_session(session)
        auto_upload = bool((session.get("params") or {}).get("auto_upload"))
        images, notes = [], []
        for video in session.get("videos") or []:
            for item in video.get("items") or []:
                upload = item.get("upload") or {}
                if upload.get("url"):
                    images.append({"kind": "screenshot", "url": upload["url"]})
                elif item.get("status") == "completed" and auto_upload:
                    error = str(upload.get("error") or "").strip()
                    notes.append(
                        f"截图上传未完成：{error}" if error else "截图已生成，但未获得图床链接"
                    )
        for image in images:
            self.repository.add_artifact(
                run["id"],
                identifier=hashlib.sha256(image["url"].encode()).hexdigest()[:32],
                kind="screenshot",
                resource=None,
                url=image["url"],
                task_id=int(task["id"]),
            )
        if finished.get("status") != "completed":
            notes.append(finished.get("error") or "截图任务未完全成功")
        return images, list(dict.fromkeys(notes))

    def _artifact_images(self, run) -> list[dict[str, Any]]:
        return [
            {"kind": item["kind"], "url": item["url"]}
            for item in run.get("artifacts", [])
            if item["kind"] in {"screenshot", "collage"} and item.get("url")
        ]

    async def _report(self, run) -> tuple[list[str], list[str]]:
        videos = self._videos(run)
        if not videos:
            return [], ["没有可用于媒体报告的文件"]
        files = self.runtime.naming("pipeline-workflow").files
        reference = files.reference("downloads", videos[0]["relative_path"])
        task, _ = self.services.processing.enqueue(
            project_id=None,
            task_type="v2_media_report",
            input_data={"resource": reference},
            idempotency_key=self._key(run, "report"),
        )
        finished = await self._wait_task(int(task["id"]))
        notes = []
        texts = []
        for artifact in finished.get("artifact_refs") or []:
            if artifact.get("kind") != "report":
                continue
            self.repository.add_artifact(
                run["id"],
                identifier=str(artifact.get("id") or secrets.token_hex(16)),
                kind="report",
                resource=artifact.get("resource"),
                url=artifact.get("url") or "",
                task_id=int(task["id"]),
            )
            try:
                path = files.path(artifact["resource"])
                texts.append(path.read_text(encoding="utf-8"))
            except Exception:
                notes.append("媒体报告文件暂时无法读取")
        if finished.get("status") != "completed" and not texts:
            notes.append(finished.get("error") or "媒体报告未生成")
        return texts, list(dict.fromkeys(notes))

    def _report_texts(self, run) -> list[str]:
        texts = []
        files = self.runtime.naming("pipeline-workflow").files
        for artifact in run.get("artifacts", []):
            if artifact["kind"] != "report" or not artifact.get("resource"):
                continue
            try:
                texts.append(files.path(artifact["resource"]).read_text(encoding="utf-8"))
            except Exception:
                continue
        return texts

    async def _torrent(self, run, contexts) -> list[str]:
        state = run.get("state") or {}
        output_relative = str(state.get("output_relative") or "").strip("/")
        if not output_relative:
            raise NamingError("pipeline_missing_output", "缺少流水线输出目录")
        title = self._release_title(run, contexts)
        filename = f"{_safe_name(title)}.torrent"
        existing = self._reusable_torrent(run, output_relative, filename)
        if existing:
            self._add_torrent_artifact(run, existing, task_id=None)
            return []
        filename = self._available_torrent_filename(run, filename)
        data = {
            "source_root_key": "downloads",
            "source_relative_path": output_relative,
            "name": _safe_name(title),
            "piece_length": "auto",
            "private": True,
            "source": "",
            "trackers": [],
            "output_relative_path": "",
            "filename": filename,
            "overwrite": False,
        }
        task, _ = self.services.processing.enqueue(
            project_id=None,
            task_type="torrent_build",
            input_data=data,
            idempotency_key=self._key(run, "torrent"),
        )
        finished = await self._wait_task(int(task["id"]))
        record = finished.get("record") or {}
        if not record:
            record = self._find_torrent_build(output_relative, filename)
            if not record:
                raise NamingError(
                    "pipeline_torrent_failed", finished.get("error") or "种子制作失败"
                )
        self._add_torrent_artifact(run, record, task_id=int(task["id"]))
        return []

    def _available_torrent_filename(self, run: dict[str, Any], filename: str) -> str:
        """Keep an orphaned same-title torrent intact by using a unique name."""
        if not self._torrent_target_exists(filename):
            return filename
        stem = filename[:-8] if filename.lower().endswith(".torrent") else filename
        run_id = str(run["id"])[:8]
        candidate = f"{stem}-{run_id}.torrent"
        suffix = 2
        while self._torrent_target_exists(candidate):
            candidate = f"{stem}-{run_id}-{suffix}.torrent"
            suffix += 1
        return candidate

    def _torrent_target_exists(self, filename: str) -> bool:
        try:
            path, _ = self.services.files.resolve(
                "torrents", filename, must_exist=False
            )
        except Exception:
            return False
        return path.exists()

    def _reusable_torrent(
        self, run: dict[str, Any], output_relative: str, filename: str
    ) -> dict[str, Any] | None:
        """Reuse a completed attempt or an existing build before creating a duplicate."""
        for artifact in run.get("artifacts", []):
            if artifact.get("kind") != "torrent":
                continue
            record = self._torrent_record(int(artifact["record_id"])) if artifact.get("record_id") else None
            if record:
                return record
        rows = self.services.database.fetch_all(
            "SELECT result_json FROM processing_tasks "
            "WHERE task_type='torrent_build' AND status='completed' AND idempotency_key LIKE ? "
            "ORDER BY id DESC",
            (f"pipeline:{run['id']}:torrent:%",),
        )
        for row in rows:
            try:
                result = json.loads(row.get("result_json") or "{}")
            except (TypeError, ValueError):
                continue
            record = result.get("record") if isinstance(result, dict) else None
            if not isinstance(record, dict) or not record.get("id"):
                continue
            if self._torrent_valid(record):
                return record
        return self._find_torrent_build(output_relative, filename)

    def _find_torrent_build(
        self, output_relative: str, filename: str
    ) -> dict[str, Any] | None:
        row = self.services.database.fetch_one(
            "SELECT * FROM torrent_builds "
            "WHERE source_root_key='downloads' AND source_relative_path=? "
            "AND output_root_key='torrents' AND output_relative_path=? "
            "AND status='completed' ORDER BY id DESC LIMIT 1",
            (output_relative, filename),
        )
        if not row:
            return None
        record = dict(row)
        record["download_url"] = f"/api/torrents/{record['id']}/file"
        return record if self._torrent_valid(record) else None

    def _torrent_record(self, record_id: int) -> dict[str, Any] | None:
        row = self.services.database.fetch_one(
            "SELECT * FROM torrent_builds WHERE id=? AND status='completed'",
            (record_id,),
        )
        if not row:
            return None
        record = dict(row)
        record["download_url"] = f"/api/torrents/{record['id']}/file"
        return record if self._torrent_valid(record) else None

    def _torrent_valid(self, record: dict[str, Any]) -> bool:
        try:
            self.services.torrents.file_path(int(record["id"]))
        except Exception:
            return False
        return True

    def _add_torrent_artifact(
        self, run: dict[str, Any], record: dict[str, Any], *, task_id: int | None
    ) -> None:
        self.repository.add_artifact(
            run["id"],
            identifier=str(record.get("info_hash") or secrets.token_hex(16)),
            kind="torrent",
            resource=None,
            url=record.get("download_url") or f"/api/torrents/{record['id']}/file",
            task_id=task_id,
            record_id=record.get("id"),
        )

    async def _snapshot(self, run, contexts, images, report_texts, warnings):
        context = contexts[0]
        release_title = self._release_title(run, contexts)
        try:
            subtitle = str(SubtitleService().render(context).get("text") or "")
        except Exception as exc:
            warnings.append(f"副标题生成失败：{exc}")
            subtitle = ""
        overview = ""
        try:
            from ..metadata.introduction import IntroductionRequest, IntroductionService
            from ..contracts import ResourceContext

            request = IntroductionRequest(
                source="current",
                automatic=False,
                context=ResourceContext.model_validate(context),
            )
            result = await IntroductionService(self.runtime.resolver.providers).build(request)
            overview = result.get("text") or ""
            warnings.extend(str(item) for item in result.get("warnings") or [])
        except Exception as exc:
            warnings.append(f"发布简介未自动生成：{exc}")
        publisher = PublishingService()
        snapshot: dict[str, Any] = {}
        for output in ("bbcode", "markdown", "html"):
            try:
                composition = publisher.compose(
                    context,
                    release_title,
                    subtitle,
                    overview,
                    images,
                    output,
                    links=[run["source_url"]],
                    report_texts=report_texts,
                )
                snapshot[output] = composition.get("content") or ""
                validation = composition.get("validation") or {}
                warnings.extend(
                    str(item.get("message"))
                    for item in validation.get("warnings") or []
                    if item.get("message")
                )
            except Exception as exc:
                warnings.append(f"{output} 发布正文生成失败：{exc}")
        snapshot.update(
            release_title=release_title,
            subtitle=subtitle,
            overview=overview,
            warnings=list(dict.fromkeys(warnings)),
        )
        return snapshot

    def _release_title(self, run, contexts) -> str:
        try:
            result = ReleaseTitleBuilder().build(contexts[0])
            return str(result.get("text") or result.get("release_title") or "").strip() or run.get("title") or "Bilibili"
        except Exception:
            return run.get("title") or "Bilibili"

    # ---------------------------------------------------------------- helpers
    def _key(self, run, step: str) -> str:
        attempt = int((run.get("state") or {}).get("attempt") or 0)
        return f"pipeline:{run['id']}:{step}:{attempt}"

    async def _wait_task(self, task_id: int, timeout: float = 900) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            task = self.services.database.get_processing_task(task_id)
            if task and task["status"] in {"completed", "failed", "cancelled"}:
                return task
            if asyncio.get_running_loop().time() >= deadline:
                raise NamingError("pipeline_task_timeout", "后台制作任务超时")
            await asyncio.sleep(1.0)

    def _retry_job(self, job_id: int) -> None:
        job = self.services.database.get_job(job_id)
        if not job or job["status"] not in {"failed", "cancelled", "auth_required"}:
            return
        self.services.database.update_job(
            job_id,
            status="queued",
            error=None,
            progress=0,
            downloaded_bytes=0,
            total_bytes=None,
            speed=None,
            eta=None,
            finished_at=None,
        )

    async def _cancel_job(self, job_id: int) -> None:
        try:
            await self.services.manager.cancel_job(job_id)
        except Exception:
            logger.warning("pipeline could not cancel download job %s", job_id, exc_info=True)
        job = self.services.database.get_job(job_id)
        if job and job["status"] in {"queued", "running"}:
            self.services.database.update_job(job_id, status="cancelled", finished_at=_now())

    def _cancel_tasks(self, identifier: str) -> None:
        prefix = f"pipeline:{identifier}:"
        rows = self.services.database.fetch_all(
            "SELECT id FROM processing_tasks WHERE status IN ('queued','running') "
            "AND idempotency_key LIKE ?",
            (prefix + "%",),
        )
        for row in rows:
            self.services.database.cancel_processing_task(int(row["id"]))
        self.services.processing.wake()

    def _mark_needs_action(self, identifier: str, stage: str, error: str) -> None:
        if not self._may_continue(identifier):
            return
        self.repository.update_run(identifier, status="needs_action", stage=stage, error=error[:2000])

    def _mark_failed(self, identifier: str, error: str) -> None:
        if not self._may_continue(identifier):
            return
        self.repository.update_run(
            identifier,
            status="failed",
            error=error[:2000],
            finished_at=_now(),
        )

    def _may_continue(self, identifier: str) -> bool:
        run = self.repository.get_run(identifier)
        return bool(
            run
            and run["status"] in {"queued", "parsing", "downloading", "finalizing"}
        )
