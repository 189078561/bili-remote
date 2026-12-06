"""HDV publication records, upload, official torrent resolution and qB seeding."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit

import httpx

from ..database import Database, utc_now
from ..downloaders import DownloaderError, DownloaderService
from ..security import SecretBox
from ..torrents import TorrentError, TorrentService, parse_torrent_file
from .cookiecloud import CookieCloudError, CookieCloudService
from .naming.errors import NamingError

HDV_UPLOAD_URL = "https://hdvideo.top/upload.php"
HDV_HOSTS = {"hdvideo.top", "www.hdvideo.top"}
PUBLICATION_STATUSES = {
    "queued",
    "uploading",
    "uploaded",
    "seeding",
    "seed_failed",
    "failed",
    "auth_required",
    "needs_review",
}
ALLOWED_CATEGORIES = {str(value) for value in range(401, 409)}
ALLOWED_MEDIA = {str(value) for value in range(10, 21)}
ALLOWED_VIDEO_CODECS = {"6", "7", "8", "9", "10", "11", "12", "14"}
ALLOWED_AUDIO_CODECS = {"1", "2", "3", "5", "7", "8", "9", "10", "11", "12", "13", "14", "15", "16", "17", "18", "19", "20", "21", "22", "23"}
ALLOWED_RESOLUTIONS = {"5", "6", "8", "9", "10", "11"}
ALLOWED_TEAMS = {"1", "2", "4", "5"}
_DETAIL_PATH = "/details.php"
_TORRENT_SUFFIX = re.compile(r"\.torrent(?:$|[?#])", re.I)
_TRACKER_PREFIXES = {"tracker", "t", "tr", "www", "announce"}
_SITE_ALIASES = {
    "hdvideo": ("hdv", "HDV"),
}


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() not in {"a", "link", "source"}:
            return
        for key, value in attrs:
            if key.lower() in {"href", "src"} and value:
                self.links.append(value)


def _canonical_hdv_detail(value: str, *, base: str = HDV_UPLOAD_URL) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    candidate = urljoin(base, text)
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in HDV_HOSTS:
        return ""
    if parsed.path.rstrip("/") != _DETAIL_PATH:
        return ""
    if not parse_qs(parsed.query).get("id"):
        return ""
    return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))


def extract_detail_url(response: httpx.Response) -> str:
    for candidate in (
        str(response.url),
        response.headers.get("location", ""),
    ):
        detail = _canonical_hdv_detail(candidate)
        if detail:
            return detail
    for match in re.finditer(
        r"""(?:https?://(?:www\.)?hdvideo\.top)?/details\.php\?[^"'<>\\\s]+""",
        response.text,
        re.I,
    ):
        detail = _canonical_hdv_detail(match.group(0), base=str(response.url))
        if detail:
            return detail
    return ""


def extract_official_torrent_url(html: str, page_url: str) -> str:
    parser = _LinkParser()
    try:
        parser.feed(html)
    except Exception:
        pass
    candidates = list(parser.links)
    candidates.extend(
        match.group(0)
        for match in re.finditer(
            r"""https://(?:www\.)?hdvideo\.top/[^"'<>\\\s]+""",
            html,
            re.I,
        )
    )
    for candidate in candidates:
        absolute = urljoin(page_url, candidate)
        try:
            parsed = urlsplit(absolute)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if host not in HDV_HOSTS or parsed.scheme.lower() != "https":
            continue
        if not (
            _TORRENT_SUFFIX.search(parsed.path + ("?" + parsed.query if parsed.query else ""))
            or parsed.path.rstrip("/").endswith("/download.php")
        ):
            continue
        return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))
    return ""


def _text(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise NamingError("invalid_publication", f"{label}不能为空")
    if len(text) > maximum:
        raise NamingError("invalid_publication", f"{label}不能超过 {maximum} 个字符")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise NamingError("invalid_publication", f"{label}包含非法字符")
    return text


def _choice(value: Any, label: str, allowed: set[str]) -> str:
    text = str(value or "").strip()
    if text not in allowed:
        raise NamingError("invalid_publication", f"{label}选项无效")
    return text


def _tags(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if not isinstance(value, (list, tuple)):
        raise NamingError("invalid_publication", "标签必须是列表")
    result: list[str] = []
    for item in value:
        text = _text(item, "标签", maximum=40)
        if text and text not in result:
            result.append(text)
    if len(result) > 20:
        raise NamingError("invalid_publication", "标签最多 20 个")
    return result


def _tracker_site(value: str) -> dict[str, Any] | None:
    tracker = str(value or "").strip()
    if not tracker:
        return None
    try:
        hostname = (urlsplit(tracker).hostname or "").strip().lower()
    except ValueError:
        return None
    labels = [label for label in hostname.split(".") if label]
    if len(labels) < 2:
        return None
    base = labels[1] if labels[0] in _TRACKER_PREFIXES else labels[0]
    site, site_name = _SITE_ALIASES.get(base, (base, base.upper()))
    return {
        "publication_id": None,
        "site": site,
        "site_name": site_name,
        "hdv_url": "",
        "status": "inferred",
        "title": "",
        "subtitle": "",
        "uploaded_at": "",
        "inferred": True,
    }


_GROUP_STATUS_ORDER = {
    "failed": 0,
    "seed_failed": 1,
    "downloading": 2,
    "checking": 3,
    "pending": 4,
    "seeding": 5,
    "paused": 6,
    "missing": 7,
    "unknown": 8,
}


def _tracker_host(value: str) -> str:
    tracker = str(value or "").strip()
    if not tracker:
        return ""
    try:
        return (urlsplit(tracker).hostname or "").strip().lower()
    except ValueError:
        return ""


def _unique_text(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _merge_torrent_group(group: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge qB copies of the same content into one card with many sites."""
    base = group[0]
    sites: list[dict[str, Any]] = []
    site_keys: set[str] = set()
    downloaders: list[dict[str, Any]] = []
    downloader_keys: set[tuple[Any, str, str]] = set()
    info_hashes: list[dict[str, Any]] = []
    hash_keys: set[str] = set()
    states: list[str] = []
    categories: list[str] = []
    save_paths: list[str] = []
    tracker_hosts: list[str] = []
    downloader_names: list[str] = []
    downloader_hosts: list[str] = []
    errors: list[str] = []
    uploaded_bytes = 0
    download_speed = 0
    upload_speed = 0
    size_bytes = 0
    progress_values: list[float] = []
    added_values: list[str] = []
    statuses: list[str] = []
    file_count = 0
    recorded = False
    in_downloader = False
    torrent_available = False
    source = "record"

    for item in group:
        for site in item.get("sites") or []:
            key = str(site.get("site") or "")
            if key and key not in site_keys:
                site_keys.add(key)
                sites.append(site)
        for downloader in item.get("downloaders") or []:
            key = (
                downloader.get("id"),
                str(downloader.get("name") or ""),
                str(downloader.get("host") or ""),
            )
            if key not in downloader_keys:
                downloader_keys.add(key)
                downloaders.append(downloader)
        info_hash = str(item.get("info_hash") or "").strip().lower()
        if info_hash and info_hash not in hash_keys:
            hash_keys.add(info_hash)
            info_hashes.append(
                {
                    "info_hash": info_hash,
                    "state": str(item.get("state") or ""),
                    "status": str(item.get("status") or "unknown"),
                    "downloader_id": item.get("downloader_id"),
                    "downloader_name": str(item.get("downloader_name") or ""),
                    "downloader_host": str(item.get("downloader_host") or ""),
                    "tracker_host": _tracker_host(str(item.get("tracker") or "")),
                    "added_on": str(item.get("added_on") or ""),
                }
            )
        state = str(item.get("state") or "").strip()
        if state:
            states.append(state)
        status = str(item.get("status") or "unknown")
        statuses.append(status)
        categories.append(str(item.get("category") or ""))
        save_paths.append(str(item.get("save_path") or ""))
        tracker_host = _tracker_host(str(item.get("tracker") or ""))
        if tracker_host:
            tracker_hosts.append(tracker_host)
        downloader_names.append(str(item.get("downloader_name") or ""))
        downloader_hosts.append(str(item.get("downloader_host") or ""))
        if item.get("error"):
            errors.append(str(item["error"]))
        uploaded_bytes += int(item.get("uploaded_bytes") or 0)
        download_speed += int(item.get("download_speed") or 0)
        upload_speed += int(item.get("upload_speed") or 0)
        size_bytes = max(size_bytes, int(item.get("size_bytes") or 0))
        progress_values.append(float(item.get("progress") or 0))
        if item.get("added_on"):
            added_values.append(str(item["added_on"]))
        file_count = max(file_count, int(item.get("file_count") or 0))
        recorded = recorded or bool(item.get("recorded"))
        in_downloader = in_downloader or bool(item.get("in_downloader"))
        torrent_available = torrent_available or bool(item.get("torrent_available"))
        if item.get("source") == "downloader":
            source = "downloader"

    unique_states = _unique_text(states)
    categories = _unique_text(categories)
    save_paths = _unique_text(save_paths)
    tracker_hosts = _unique_text(tracker_hosts)
    downloader_names = _unique_text(downloader_names)
    downloader_hosts = _unique_text(downloader_hosts)
    errors = _unique_text(errors)
    status = min(
        statuses or ["unknown"],
        key=lambda value: _GROUP_STATUS_ORDER.get(value, 99),
    )
    added_on = max(added_values) if added_values else ""
    ratio = uploaded_bytes / size_bytes if size_bytes > 0 else 0.0
    return {
        "info_hash": str(base.get("info_hash") or ""),
        "info_hashes": info_hashes,
        "torrent_count": max(1, len(info_hashes)),
        "name": str(base.get("name") or base.get("filename") or ""),
        "filename": str(base.get("filename") or base.get("name") or ""),
        "size_bytes": size_bytes,
        "progress": min(progress_values) if progress_values else 0.0,
        "state": unique_states[0] if len(unique_states) == 1 else "",
        "states": unique_states,
        "status": status,
        "category": " / ".join(categories),
        "save_path": " / ".join(save_paths),
        "save_paths": save_paths,
        "tracker": str(base.get("tracker") or ""),
        "tracker_hosts": tracker_hosts,
        "announce": str(base.get("announce") or base.get("tracker") or ""),
        "ratio": ratio,
        "download_speed": download_speed,
        "upload_speed": upload_speed,
        "uploaded_bytes": uploaded_bytes,
        "added_on": added_on,
        "downloader_id": base.get("downloader_id"),
        "downloader_name": " / ".join(downloader_names),
        "downloader_host": " / ".join(downloader_hosts),
        "downloaders": downloaders,
        "sites": sites,
        "recorded": recorded,
        "in_downloader": in_downloader,
        "source": source,
        "file_count": file_count,
        "torrent_available": torrent_available,
        "error": "；".join(errors),
        "_sort": added_on,
    }


def _decode_json(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


class PublicationRepository:
    _JSON_FIELDS = {
        "warnings": "warnings_json",
        "input": "input_json",
        "result": "result_json",
    }
    _FIELDS = {
        "status",
        "hdv_url",
        "official_torrent_path",
        "error",
        "finished_at",
        "downloader_id",
        "site",
        "site_name",
    }

    def create_seed_record(
        self,
        *,
        publication_id: int,
        downloader_id: int | None,
        seed: dict[str, Any],
        torrent_meta: dict[str, Any],
        error: str | None = None,
        status: str = "seeding",
        torrent_path: str = "",
    ) -> dict[str, Any]:
        now = utc_now()
        identifier = self.database.execute(
            """
            INSERT INTO pt_seed_records(
                publication_id,downloader_id,downloader_name,downloader_host,
                status,info_hash,filename,size_bytes,file_count,announce,
                save_path,category,paused,error,torrent_path,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                publication_id,
                downloader_id,
                str(seed.get("downloader_name") or ""),
                str(seed.get("downloader_host") or ""),
                status,
                str(torrent_meta.get("info_hash") or ""),
                str(seed.get("filename") or torrent_meta.get("name") or ""),
                int(torrent_meta.get("size_bytes") or 0),
                int(torrent_meta.get("file_count") or 0),
                str(torrent_meta.get("announce") or ""),
                str(seed.get("save_path") or ""),
                str(seed.get("category") or ""),
                1 if seed.get("paused") else 0,
                error,
                torrent_path,
                now,
                now,
            ),
        )
        return self._decode_seed(self.get_seed_record(identifier))

    def get_seed_record(self, identifier: int) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pt_seed_records WHERE id=?", (identifier,)
        )
        if row is None:
            return None
        return dict(row)

    @staticmethod
    def _decode_seed(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "publication_id": row["publication_id"],
            "downloader_id": row.get("downloader_id"),
            "downloader_name": row.get("downloader_name") or "",
            "downloader_host": row.get("downloader_host") or "",
            "status": row.get("status") or "seeding",
            "info_hash": row.get("info_hash") or "",
            "filename": row.get("filename") or "",
            "size_bytes": row.get("size_bytes") or 0,
            "file_count": row.get("file_count") or 0,
            "announce": row.get("announce") or "",
            "save_path": row.get("save_path") or "",
            "category": row.get("category") or "",
            "paused": bool(row.get("paused")),
            "error": row.get("error") or "",
            "torrent_available": bool(row.get("torrent_path")),
            "publication": None,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def list_seed_records(
        self,
        *,
        publication_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if publication_id:
            clauses.append("publication_id=?")
            params.append(publication_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 2000)))
        rows = self.database.fetch_all(
            f"SELECT * FROM pt_seed_records {where} "
            "ORDER BY updated_at DESC,id DESC LIMIT ?",
            tuple(params),
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            item = self._decode_seed(row)
            if item is None:
                continue
            item["publication"] = self.public(self.get(row["publication_id"]))
            items.append(item)
        return items

    def public(self, record: dict[str, Any] | None) -> dict[str, Any] | None:
        if record is None:
            return None
        return {
            "id": record["id"],
            "pipeline_id": record["pipeline_id"],
            "torrent_build_id": record["torrent_build_id"],
            "downloader_id": record.get("downloader_id"),
            "status": record["status"],
            "hdv_url": record.get("hdv_url") or "",
            "official_torrent_available": bool(record.get("official_torrent_path")),
            "error": record.get("error") or "",
            "warnings": record.get("warnings") or [],
            "input": record.get("input") or {},
            "result": record.get("result") or {},
            "site": record.get("site") or "hdv",
            "site_name": record.get("site_name") or "HDV",
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
            "finished_at": record.get("finished_at"),
        }

    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _decode(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item["warnings"] = _decode_json(item.pop("warnings_json", ""), [])
        item["input"] = _decode_json(item.pop("input_json", ""), {})
        item["result"] = _decode_json(item.pop("result_json", ""), {})
        return item

    def create(
        self,
        *,
        pipeline_id: str,
        torrent_build_id: int,
        downloader_id: int | None,
        input_data: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        identifier = self.database.execute(
            """
            INSERT INTO pt_publications(
                pipeline_id,torrent_build_id,downloader_id,status,
                warnings_json,input_json,result_json,created_at,updated_at
            ) VALUES (?,?,?,'queued','[]',?,'{}',?,?)
            """,
            (
                pipeline_id,
                torrent_build_id,
                downloader_id,
                json.dumps(input_data, ensure_ascii=False),
                now,
                now,
            ),
        )
        record = self.get(identifier)
        assert record is not None
        return record

    def get(self, identifier: int) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pt_publications WHERE id=?", (identifier,)
        )
        return self._decode(row)

    def latest_for_pipeline(self, pipeline_id: str) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pt_publications WHERE pipeline_id=? "
            "ORDER BY updated_at DESC,id DESC LIMIT 1",
            (pipeline_id,),
        )
        return self._decode(row)

    def list(
        self,
        *,
        pipeline_id: str | None = None,
        status: str | None = None,
        site: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if pipeline_id:
            clauses.append("pipeline_id=?")
            params.append(pipeline_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if site:
            clauses.append("site=?")
            params.append(site)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.database.fetch_all(
            f"SELECT * FROM pt_publications {where} "
            "ORDER BY updated_at DESC,id DESC LIMIT ?",
            tuple(params + [max(1, min(int(limit), 200))]),
        )
        return [item for row in rows if (item := self._decode(row)) is not None]

    def update(self, identifier: int, **values: Any) -> dict[str, Any]:
        assignments = ["updated_at=?"]
        params: list[Any] = [utc_now()]
        for key, value in values.items():
            if key in self._JSON_FIELDS:
                assignments.append(f"{self._JSON_FIELDS[key]}=?")
                params.append(json.dumps(value, ensure_ascii=False))
            elif key in self._FIELDS:
                assignments.append(f"{key}=?")
                params.append(value)
            else:
                raise KeyError(f"unknown publication field: {key}")
        params.append(identifier)
        self.database.execute(
            f"UPDATE pt_publications SET {','.join(assignments)} WHERE id=?",
            tuple(params),
        )
        record = self.get(identifier)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        return record

    def delete_for_pipeline(self, pipeline_id: str) -> None:
        self.database.execute(
            "DELETE FROM pt_publications WHERE pipeline_id=?", (pipeline_id,)
        )


class PublicationService:
    def __init__(
        self,
        settings,
        database: Database,
        secrets: SecretBox,
        cookiecloud: CookieCloudService,
        downloaders: DownloaderService,
        torrents: TorrentService,
        *,
        client_factory: Callable[[str, float], httpx.Client] | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.secrets = secrets
        self.cookiecloud = cookiecloud
        self.downloaders = downloaders
        self.torrents = torrents
        self.repository = PublicationRepository(database)
        self._client_factory = client_factory or self._build_client
        self._enqueue: Callable[[int], Any] | None = None

    @staticmethod
    def _build_client(url: str, timeout: float) -> httpx.Client:
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 Bili-Remote/2.0"},
        )

    def bind_enqueue(self, callback: Callable[[int], Any]) -> None:
        self._enqueue = callback

    def _enqueue_task(self, publication_id: int) -> Any:
        if self._enqueue is None:
            raise NamingError("publisher_unavailable", "发布执行器尚未接入", status=503)
        return self._enqueue(publication_id)

    def _pipeline(self, pipeline_id: str) -> dict[str, Any]:
        row = self.database.fetch_one(
            "SELECT * FROM pipeline_runs WHERE id=?", (pipeline_id,)
        )
        if row is None:
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        snapshot = self.database.fetch_one(
            "SELECT * FROM pipeline_release_snapshots WHERE pipeline_id=?",
            (pipeline_id,),
        )
        artifacts = self.database.fetch_all(
            "SELECT * FROM pipeline_artifacts WHERE pipeline_id=? AND kind='torrent' "
            "ORDER BY created_at,id",
            (pipeline_id,),
        )
        return {
            "run": dict(row),
            "snapshot": dict(snapshot) if snapshot else None,
            "torrent_artifacts": [dict(item) for item in artifacts],
        }

    def _torrent_options(self, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[int] = set()
        for artifact in artifacts:
            record_id = artifact.get("record_id")
            if not isinstance(record_id, int) or record_id in seen:
                continue
            row = self.database.fetch_one(
                "SELECT id,name,output_relative_path,total_size_bytes,status "
                "FROM torrent_builds WHERE id=?",
                (record_id,),
            )
            if row is None or row.get("status") != "completed":
                continue
            seen.add(record_id)
            result.append(
                {
                    "id": record_id,
                    "name": row.get("name") or row.get("output_relative_path") or f"{record_id}.torrent",
                    "relative_path": row.get("output_relative_path") or "",
                    "size": row.get("total_size_bytes") or 0,
                    "url": f"/api/torrents/{record_id}/file",
                }
            )
        return result

    def _downloader_options(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "enabled": item["enabled"],
                "is_default": item["is_default"],
                "category": item["category"],
                "save_path": item["save_path"],
                "paused": item["paused"],
            }
            for item in self.downloaders.list()
            if item["enabled"]
        ]

    def options(self, pipeline_id: str) -> dict[str, Any]:
        if not pipeline_id:
            raise NamingError("pipeline_required", "请选择一个自动流程")
        data = self._pipeline(pipeline_id)
        snapshot = data["snapshot"] or {}
        stored = self.database.get_settings()
        downloaders = self._downloader_options()
        selected = self.downloaders.default_id()
        if selected is None and downloaders:
            selected = downloaders[0]["id"]
        return {
            "pipeline": {
                "id": data["run"]["id"],
                "title": data["run"].get("title") or "",
                "status": data["run"].get("status") or "",
                "source_url": data["run"].get("source_url") or "",
            },
            "snapshot": {
                "release_title": snapshot.get("release_title") or "",
                "subtitle": snapshot.get("subtitle") or "",
                "description": snapshot.get("bbcode") or snapshot.get("overview") or "",
                "warnings": _decode_json(snapshot.get("warnings_json") or "[]", []),
            },
            "torrents": self._torrent_options(data["torrent_artifacts"]),
            "downloaders": downloaders,
            "defaults": {
                "downloader_id": selected,
                "category": "401",
                "medium": "10",
                "video_codec": "7",
                "audio_codec": "1",
                "resolution": "5",
                "team": str(stored.get("pt_default_team") or "1"),
            },
            "publication": self._public(self.repository.latest_for_pipeline(pipeline_id)),
        }

    def _public(self, record: dict[str, Any] | None) -> dict[str, Any] | None:
        return self.repository.public(record)

    def get(self, identifier: int) -> dict[str, Any]:
        record = self.repository.get(identifier)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        return self._public(record) or {}

    def list(
        self,
        *,
        pipeline_id: str | None = None,
        status: str | None = None,
        site: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        if status and status not in PUBLICATION_STATUSES:
            raise NamingError("invalid_status", "发布状态无效")
        if site and site not in self.cookiecloud.site_names():
            raise NamingError("invalid_site", "站点无效")
        items = [
            item
            for record in self.repository.list(
                pipeline_id=pipeline_id, status=status, site=site, limit=limit
            )
            if (item := self._public(record)) is not None
        ]
        return {"items": items}

    def seed_records(
        self,
        *,
        publication_id: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        items = self.repository.list_seed_records(
            publication_id=publication_id, limit=limit
        )
        return {"items": items}

    @staticmethod
    def _site_entry(seed: dict[str, Any]) -> dict[str, Any] | None:
        publication = seed.get("publication") or {}
        site = str(publication.get("site") or "").strip()
        if not site:
            return None
        result = publication.get("result") or {}
        input_data = publication.get("input") or {}
        return {
            "publication_id": publication.get("id"),
            "site": site,
            "site_name": str(publication.get("site_name") or site.upper()),
            "hdv_url": str(publication.get("hdv_url") or ""),
            "status": str(publication.get("status") or ""),
            "title": str(input_data.get("title") or result.get("title") or ""),
            "subtitle": str(input_data.get("subtitle") or result.get("subtitle") or ""),
            "uploaded_at": str(
                result.get("uploaded_at")
                or publication.get("finished_at")
                or publication.get("updated_at")
                or ""
            ),
        }

    def seeding_torrents(self, *, limit: int = 200) -> dict[str, Any]:
        """Merge qBittorrent torrents with publication records by info hash."""
        page_size = max(1, min(int(limit), 500))
        seed_records = self.repository.list_seed_records(limit=1000)
        sites_by_hash: dict[str, list[dict[str, Any]]] = {}
        records_by_hash: dict[str, dict[str, Any]] = {}
        for seed in seed_records:
            info_hash = str(seed.get("info_hash") or "").strip().lower()
            if not info_hash:
                continue
            records_by_hash.setdefault(info_hash, seed)
            entry = self._site_entry(seed)
            if entry is None:
                continue
            entries = sites_by_hash.setdefault(info_hash, [])
            if not any(item["site"] == entry["site"] for item in entries):
                entries.append(entry)

        downloaders = [item for item in self.downloaders.list() if item.get("enabled")]
        errors: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        by_hash: dict[str, dict[str, Any]] = {}
        for downloader in downloaders:
            try:
                torrents = self.downloaders.list_torrents(
                    int(downloader["id"]), limit=page_size
                )
            except DownloaderError as exc:
                errors.append(
                    {
                        "downloader_id": downloader["id"],
                        "downloader_name": downloader["name"],
                        "message": str(exc),
                    }
                )
                continue
            for torrent in torrents:
                info_hash = torrent["info_hash"]
                sites = sites_by_hash.get(info_hash, [])
                if not sites:
                    inferred = _tracker_site(torrent.get("tracker") or "")
                    sites = [inferred] if inferred else []
                record = records_by_hash.get(info_hash)
                current = by_hash.get(info_hash)
                if current is not None:
                    current["downloaders"].append(
                        {
                            "id": torrent["downloader_id"],
                            "name": torrent["downloader_name"],
                            "host": torrent["downloader_host"],
                            "state": torrent["state"],
                        }
                    )
                    continue
                item = dict(torrent)
                item.update(
                    {
                        "sites": sites,
                        "recorded": record is not None,
                        "in_downloader": True,
                        "source": "downloader",
                        "file_count": int(record.get("file_count") or 0) if record else 0,
                        "announce": torrent["tracker"]
                        or (str(record.get("announce") or "") if record else ""),
                        "torrent_available": bool(record and record.get("torrent_available")),
                        "downloaders": [
                            {
                                "id": torrent["downloader_id"],
                                "name": torrent["downloader_name"],
                                "host": torrent["downloader_host"],
                                "state": torrent["state"],
                            }
                        ],
                        "_sort": torrent["added_on"],
                    }
                )
                items.append(item)
                by_hash[info_hash] = item

        for info_hash, record in records_by_hash.items():
            if info_hash in by_hash:
                continue
            sites = sites_by_hash.get(info_hash, [])
            if not sites:
                inferred = _tracker_site(str(record.get("announce") or ""))
                sites = [inferred] if inferred else []
            items.append(
                {
                    "info_hash": info_hash,
                    "name": str(record.get("filename") or ""),
                    "size_bytes": int(record.get("size_bytes") or 0),
                    "progress": 0.0,
                    "state": "",
                    "status": (
                        "missing"
                        if downloaders and not errors
                        else str(record.get("status") or "unknown")
                    ),
                    "category": str(record.get("category") or ""),
                    "save_path": str(record.get("save_path") or ""),
                    "tracker": str(record.get("announce") or ""),
                    "announce": str(record.get("announce") or ""),
                    "ratio": 0.0,
                    "download_speed": 0,
                    "upload_speed": 0,
                    "uploaded_bytes": 0,
                    "added_on": str(record.get("created_at") or ""),
                    "downloader_id": record.get("downloader_id"),
                    "downloader_name": str(record.get("downloader_name") or ""),
                    "downloader_host": str(record.get("downloader_host") or ""),
                    "downloaders": [],
                    "sites": sites,
                    "recorded": True,
                    "in_downloader": False,
                    "source": "record",
                    "file_count": int(record.get("file_count") or 0),
                    "torrent_available": bool(record.get("torrent_available")),
                    "_sort": str(record.get("updated_at") or ""),
                }
            )

        groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        for item in items:
            name = str(item.get("name") or "").strip()
            if item.get("source") == "downloader":
                key = (
                    ("torrent", name.casefold(), int(item.get("size_bytes") or 0))
                    if name
                    else ("hash", item.get("info_hash"))
                )
            else:
                key = ("record", item.get("info_hash") or id(item))
            groups.setdefault(key, []).append(item)

        merged = [_merge_torrent_group(group) for group in groups.values()]
        merged.sort(key=lambda item: item.get("_sort") or "", reverse=True)
        for item in merged:
            item.pop("_sort", None)
        return {
            "items": merged,
            "errors": errors,
            "downloader_count": len(downloaders),
        }

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        pipeline_id = _text(data.get("pipeline_id"), "流水线", maximum=64, required=True)
        if not re.fullmatch(r"[a-f0-9]{16,64}", pipeline_id):
            raise NamingError("pipeline_not_found", "流水线不存在", status=404)
        pipeline = self._pipeline(pipeline_id)
        run = pipeline["run"]
        if run.get("status") not in {"ready", "needs_action"}:
            raise NamingError(
                "pipeline_not_ready",
                "自动流程尚未生成发布资料，暂时不能发布",
                status=409,
            )
        if not pipeline["snapshot"]:
            raise NamingError("snapshot_missing", "发布资料尚未生成", status=409)
        existing = self.repository.latest_for_pipeline(pipeline_id)
        if existing is not None:
            if existing["status"] in {"queued", "uploading", "uploaded", "seeding"}:
                raise NamingError("publication_in_progress", "该流程已有发布任务", status=409)
            if existing.get("hdv_url"):
                raise NamingError(
                    "publication_already_uploaded",
                    "该流程已经上传过 HDV，请使用重试做种或重新解析",
                    status=409,
                )
            raise NamingError(
                "publication_exists",
                "该流程已有发布记录，请使用重试而不是重复上传",
                status=409,
            )
        torrent_build_id = data.get("torrent_build_id")
        if not isinstance(torrent_build_id, int):
            try:
                torrent_build_id = int(torrent_build_id)
            except (TypeError, ValueError) as exc:
                raise NamingError("invalid_publication", "请选择种子文件") from exc
        available = {item["id"] for item in self._torrent_options(pipeline["torrent_artifacts"])}
        if torrent_build_id not in available:
            raise NamingError("torrent_not_found", "种子不属于该自动流程", status=404)

        selected_downloader = data.get("downloader_id")
        if selected_downloader in {None, ""}:
            downloader_id = self.downloaders.default_id()
        else:
            try:
                downloader_id = int(selected_downloader)
            except (TypeError, ValueError) as exc:
                raise NamingError("invalid_publication", "下载器选项无效") from exc
        if downloader_id is None:
            raise NamingError("downloader_required", "请先添加并启用 qBittorrent 下载器")
        downloader = self.downloaders.get(downloader_id)
        if not downloader.get("enabled"):
            raise NamingError("downloader_disabled", "所选下载器未启用")

        title = _text(data.get("title"), "主标题", maximum=300, required=True)
        subtitle = _text(data.get("subtitle"), "副标题", maximum=500)
        description = _text(data.get("description"), "简介", maximum=400_000)
        if not description:
            description = str((pipeline["snapshot"] or {}).get("bbcode") or "")
        source_url = _text(data.get("source_url"), "来源链接", maximum=500)
        values = {
            "pipeline_id": pipeline_id,
            "torrent_build_id": torrent_build_id,
            "downloader_id": downloader_id,
            "title": title,
            "subtitle": subtitle,
            "description": description,
            "source_url": source_url,
            "category": _choice(data.get("category"), "分类", ALLOWED_CATEGORIES),
            "medium": _choice(data.get("medium"), "介质", ALLOWED_MEDIA),
            "video_codec": _choice(data.get("video_codec"), "视频编码", ALLOWED_VIDEO_CODECS),
            "audio_codec": _choice(data.get("audio_codec"), "音频编码", ALLOWED_AUDIO_CODECS),
            "resolution": _choice(data.get("resolution"), "分辨率", ALLOWED_RESOLUTIONS),
            "team": _choice(data.get("team"), "制作组", ALLOWED_TEAMS),
            "tags": _tags(data.get("tags")),
            "paused": bool(data.get("paused", downloader.get("paused", False))),
        }
        record = self.repository.create(
            pipeline_id=pipeline_id,
            torrent_build_id=torrent_build_id,
            downloader_id=downloader_id,
            input_data=values,
        )
        self._enqueue_task(int(record["id"]))
        return self.get(int(record["id"]))

    def retry(self, identifier: int) -> dict[str, Any]:
        record = self.repository.get(identifier)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        if record.get("hdv_url"):
            raise NamingError(
                "retry_seed_required",
                "该记录已经上传 HDV，只能重试做种或重新解析",
                status=409,
            )
        if record["status"] not in {"failed", "auth_required"}:
            raise NamingError("publication_not_retryable", "当前状态不允许重试上传", status=409)
        self.repository.update(
            identifier,
            status="queued",
            error=None,
            finished_at=None,
        )
        self._enqueue_task(identifier)
        return self.get(identifier)

    def retry_seed(self, identifier: int) -> dict[str, Any]:
        record = self.repository.get(identifier)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        if not record.get("hdv_url"):
            raise NamingError("publication_not_uploaded", "尚未上传 HDV，不能重试做种", status=409)
        if record["status"] not in {"uploaded", "seed_failed", "needs_review", "auth_required"}:
            raise NamingError("publication_not_retryable", "当前状态不允许重试做种", status=409)
        self.repository.update(
            identifier,
            status="uploaded",
            error=None,
            finished_at=None,
        )
        self._enqueue_task(identifier)
        return self.get(identifier)

    def resolve(self, identifier: int, data: dict[str, Any]) -> dict[str, Any]:
        record = self.repository.get(identifier)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        if record["status"] not in {"needs_review", "auth_required", "seed_failed"}:
            raise NamingError("publication_not_retryable", "当前状态不允许重新解析", status=409)
        requested = str(data.get("hdv_url") or "").strip()
        if requested:
            detail = _canonical_hdv_detail(requested)
            if not detail:
                raise NamingError(
                    "invalid_hdv_url",
                    "请填写 hdvideo.top 的 HTTPS 种子详情页链接",
                )
        else:
            detail = str(record.get("hdv_url") or "")
        if not detail:
            raise NamingError(
                "hdv_url_required",
                "上传结果未确认，请提供已发布条目的详情页链接",
            )
        result = dict(record.get("result") or {})
        result.pop("official_torrent_size", None)
        self.repository.update(
            identifier,
            status="uploaded",
            hdv_url=detail,
            official_torrent_path="",
            error=None,
            finished_at=None,
            result=result,
        )
        self._enqueue_task(identifier)
        return self.get(identifier)

    def execute(self, publication_id: int, should_cancel) -> dict[str, Any]:
        record = self.repository.get(publication_id)
        if record is None:
            raise NamingError("publication_not_found", "发布记录不存在", status=404)
        if record["status"] == "seeding":
            return self.get(publication_id)
        if record["status"] == "needs_review" and not record.get("hdv_url"):
            raise NamingError(
                "publication_needs_review",
                "上传结果未知，请核对 HDV 后填写详情页链接",
                status=409,
            )
        if should_cancel():
            raise NamingError("cancelled", "发布已取消", status=409)
        credential = self._credential(publication_id, record)
        warnings = list(record.get("warnings") or [])
        if credential["warning"]:
            warnings.append(credential["warning"])

        if not record.get("hdv_url"):
            detail = self._upload(publication_id, record, credential["value"], warnings)
            record = self.repository.update(
                publication_id,
                status="uploaded",
                hdv_url=detail,
                error=None,
                warnings=warnings,
                finished_at=None,
            )
        else:
            detail = str(record["hdv_url"])

        if should_cancel():
            raise NamingError("cancelled", "发布已取消", status=409)
        official_path = str(record.get("official_torrent_path") or "")
        if not official_path or not Path(official_path).is_file():
            try:
                official_path, torrent_size = self._fetch_official_torrent(
                    publication_id, detail, credential["value"]
                )
            except NamingError as exc:
                self.repository.update(
                    publication_id,
                    status="auth_required" if exc.code == "auth_required" else "needs_review",
                    error=exc.message,
                    warnings=warnings,
                )
                raise
            record = self.repository.update(
                publication_id,
                official_torrent_path=official_path,
                warnings=warnings,
            )
            result = dict(record.get("result") or {})
            result["official_torrent_size"] = torrent_size
            try:
                with open(official_path, "rb") as handle:
                    torrent_meta = parse_torrent_file(handle.read())
                result["official_torrent_meta"] = torrent_meta
            except (OSError, TorrentError):
                torrent_meta = {}
            record = self.repository.update(
                publication_id, result=result, warnings=warnings
            )
        else:
            torrent_meta = dict((record.get("result") or {}).get("official_torrent_meta") or {})
            if not torrent_meta:
                try:
                    with open(official_path, "rb") as handle:
                        torrent_meta = parse_torrent_file(handle.read())
                except (OSError, TorrentError):
                    torrent_meta = {}

        if should_cancel():
            raise NamingError("cancelled", "发布已取消", status=409)
        return self._seed(publication_id, record, official_path, warnings, torrent_meta)

    def _credential(self, publication_id: int, record: dict[str, Any]) -> dict[str, str]:
        site = str(record.get("site") or "hdv")
        try:
            self.cookiecloud.sync()
        except CookieCloudError as exc:
            try:
                stored = self.cookiecloud.stored_credential(site)
            except CookieCloudError:
                stored = ""
            if stored:
                return {
                    "value": stored,
                    "warning": f"CookieCloud 同步失败，已使用 {site} 上次成功同步的凭据：{exc.message}",
                }
            self.repository.update(
                publication_id,
                status="auth_required",
                error=exc.message,
            )
            raise NamingError("auth_required", exc.message, status=409) from exc
        stored = self.cookiecloud.stored_credential(site)
        if not stored:
            message = f"尚未同步到站点 {site} 的凭据，请先在 CookieCloud 中同步"
            self.repository.update(
                publication_id,
                status="auth_required",
                error=message,
            )
            raise NamingError("auth_required", message, status=409) from None
        return {"value": stored, "warning": ""}

    def _upload(
        self,
        publication_id: int,
        record: dict[str, Any],
        credential: str,
        warnings: list[str],
    ) -> str:
        values = record.get("input") or {}
        build = self.database.fetch_one(
            "SELECT * FROM torrent_builds WHERE id=?", (record["torrent_build_id"],)
        )
        if build is None:
            self.repository.update(
                publication_id, status="failed", error="种子记录不存在"
            )
            raise NamingError("torrent_not_found", "种子记录不存在", status=404)
        try:
            path = self.torrents.file_path(int(record["torrent_build_id"]))
            torrent_bytes = path.read_bytes()
        except (TorrentError, OSError) as exc:
            self.repository.update(
                publication_id, status="failed", error=str(exc)
            )
            raise NamingError("torrent_unreadable", str(exc), status=422) from exc
        filename = str(build.get("name") or path.name)
        if not filename.lower().endswith(".torrent"):
            filename = f"{filename}.torrent"
        self.repository.update(
            publication_id,
            status="uploading",
            error=None,
            warnings=warnings,
        )
        data = self._upload_fields(values)
        try:
            with self._client_factory(HDV_UPLOAD_URL, 180.0) as client:
                response = client.post(
                    HDV_UPLOAD_URL,
                    headers={"Cookie": credential},
                    data=data,
                    files={
                        "file": (
                            filename,
                            torrent_bytes,
                            "application/x-bittorrent",
                        )
                    },
                )
        except httpx.HTTPError as exc:
            message = f"HDV 上传连接中断，结果未知：{exc}"
            self.repository.update(
                publication_id, status="needs_review", error=message
            )
            raise NamingError("upload_unconfirmed", message, status=502) from exc
        if response.status_code in {401, 403}:
            message = "HDV 登录失效，请重新同步站点凭据"
            self.repository.update(
                publication_id, status="auth_required", error=message
            )
            raise NamingError("auth_required", message, status=409)
        if response.status_code >= 400:
            message = f"HDV 上传失败：HTTP {response.status_code}"
            self.repository.update(
                publication_id, status="failed", error=message
            )
            raise NamingError("upload_failed", message, status=502)
        detail = extract_detail_url(response)
        if not detail:
            message = "HDV 已返回响应，但未能确认发布详情页；请核对后填写详情页链接"
            self.repository.update(
                publication_id, status="needs_review", error=message
            )
            raise NamingError("upload_unconfirmed", message, status=502)
        result = dict(record.get("result") or {})
        result["hdv_url"] = detail
        result["uploaded_at"] = utc_now()
        self.repository.update(
            publication_id,
            status="uploaded",
            hdv_url=detail,
            error=None,
            warnings=warnings,
            result=result,
        )
        return detail

    @staticmethod
    def _upload_fields(values: dict[str, Any]) -> dict[str, Any]:
        tags = [str(tag) for tag in values.get("tags") or []]
        data: dict[str, Any] = {
            "name": str(values.get("title") or ""),
            "small_descr": str(values.get("subtitle") or ""),
            "url": str(values.get("source_url") or ""),
            "pt_gen": "",
            "nfo": "",
            "descr": str(values.get("description") or ""),
            "type": str(values.get("category") or ""),
            "medium_sel[4]": str(values.get("medium") or ""),
            "codec_sel[4]": str(values.get("video_codec") or ""),
            "audiocodec_sel[4]": str(values.get("audio_codec") or ""),
            "standard_sel[4]": str(values.get("resolution") or ""),
            "team_sel[4]": str(values.get("team") or ""),
        }
        if tags:
            data["tags[4][]"] = tags
        return data

    def _fetch_official_torrent(
        self, publication_id: int, detail_url: str, credential: str
    ) -> tuple[str, int]:
        try:
            with self._client_factory(detail_url, 60.0) as client:
                page = client.get(detail_url, headers={"Cookie": credential})
                if page.status_code in {401, 403}:
                    raise NamingError(
                        "auth_required",
                        "已发布到 HDV，但读取详情页需要重新同步站点凭据",
                        status=409,
                    )
                if page.status_code != 200:
                    raise NamingError(
                        "official_torrent_missing",
                        f"已发布到 HDV，但详情页返回 HTTP {page.status_code}",
                        status=502,
                    )
                torrent_url = extract_official_torrent_url(page.text, detail_url)
                if not torrent_url:
                    raise NamingError(
                        "official_torrent_missing",
                        "已发布到 HDV，但未找到官方种子下载链接",
                        status=502,
                    )
                download = client.get(torrent_url, headers={"Cookie": credential})
        except httpx.HTTPError as exc:
            raise NamingError(
                "official_torrent_unreachable",
                f"已发布到 HDV，但下载官方种子失败：{exc}",
                status=502,
            ) from exc
        if download.status_code != 200:
            raise NamingError(
                "official_torrent_unreachable",
                f"已发布到 HDV，但下载官方种子返回 HTTP {download.status_code}",
                status=502,
            )
        content = download.content
        if not content or len(content) > 16 * 1024 * 1024 or not content.startswith(b"d"):
            raise NamingError(
                "official_torrent_invalid",
                "已发布到 HDV，但官方种子文件无效",
                status=502,
            )
        directory = self.settings.runtime_dir / "pt-publications" / str(publication_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        suffix = torrent_url.split("?", 1)[0].rsplit("/", 1)[-1] or "official.torrent"
        if not suffix.lower().endswith(".torrent"):
            suffix = "official.torrent"
        target = directory / f"{quote(suffix, safe='._-')}"
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(content)
        os.chmod(temporary, 0o600)
        temporary.replace(target)
        return str(target), len(content)

    def _seed(
        self,
        publication_id: int,
        record: dict[str, Any],
        official_path: str,
        warnings: list[str],
        torrent_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        values = record.get("input") or {}
        downloader_id = record.get("downloader_id")
        if not isinstance(downloader_id, int):
            self.repository.create_seed_record(
                publication_id=publication_id,
                downloader_id=None,
                seed={},
                torrent_meta=torrent_meta or {},
                error="发布记录没有可用的 qBittorrent 下载器",
                status="seed_failed",
                torrent_path=official_path,
            )
            self.repository.update(
                publication_id,
                status="seed_failed",
                error="发布记录没有可用的 qBittorrent 下载器",
            )
            raise NamingError(
                "downloader_required", "发布记录没有可用的 qBittorrent 下载器", status=409
            )
        try:
            torrent_bytes = Path(official_path).read_bytes()
            result = self.downloaders.add_torrent(
                downloader_id,
                torrent_bytes,
                Path(official_path).name,
                paused=bool(values.get("paused", False)),
            )
        except (DownloaderError, OSError) as exc:
            message = f"已发布到 HDV，但加入 qBittorrent 做种失败：{exc}"
            self.repository.create_seed_record(
                publication_id=publication_id,
                downloader_id=downloader_id,
                seed={},
                torrent_meta=torrent_meta or {},
                error=message,
                status="seed_failed",
                torrent_path=official_path,
            )
            self.repository.update(
                publication_id,
                status="seed_failed",
                error=message,
                warnings=warnings,
            )
            raise NamingError("seed_failed", message, status=502) from exc
        stored = dict(record.get("result") or {})
        stored.update({"seed": result, "seeded_at": utc_now()})
        self.repository.create_seed_record(
            publication_id=publication_id,
            downloader_id=downloader_id,
            seed=result,
            torrent_meta=torrent_meta or {},
            torrent_path=official_path,
        )
        self.repository.update(
            publication_id,
            status="seeding",
            error=None,
            warnings=warnings,
            result=stored,
            finished_at=utc_now(),
        )
        return self.get(publication_id)
