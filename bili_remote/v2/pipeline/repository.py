"""SQLite persistence for pipeline projections.

The pipeline owns only orchestration state and real artifact references. It
does not store publication drafts; the final release snapshot is an explicit,
read-only exception.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from typing import Any

from ...database import utc_now

ACTIVE_STATUSES = ("queued", "parsing", "downloading", "finalizing", "needs_action")
TERMINAL_STATUSES = ("ready", "failed", "cancelled")

_RUN_JSON_FIELDS = {"warnings": "warnings_json", "state": "state_json"}
_RUN_FIELDS = {
    "title",
    "cover_url",
    "status",
    "stage",
    "output_dir",
    "error",
    "started_at",
    "finished_at",
    "source_url",
    "api_mode",
    "scope",
}
_ITEM_FIELDS = {
    "job_id",
    "title",
    "status",
    "error",
    "bvid",
    "season_id",
    "ep_id",
    "cid",
    "page",
}


class PipelineRepository:
    def __init__(self, database) -> None:
        self.database = database

    @staticmethod
    def _decode_run(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        for source, column in _RUN_JSON_FIELDS.items():
            try:
                item[source] = json.loads(item.pop(column) or "null")
            except (TypeError, ValueError):
                item[source] = [] if source == "warnings" else {}
        return item

    @staticmethod
    def _decode_artifact(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        try:
            item["resource"] = json.loads(item.pop("resource_json") or "null")
        except (TypeError, ValueError):
            item["resource"] = None
        return item

    def find_active(self, active_key: str) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pipeline_runs WHERE active_key=? AND status IN "
            "('queued','parsing','downloading','finalizing','needs_action') "
            "ORDER BY created_at DESC LIMIT 1",
            (active_key,),
        )
        return self._decode_run(row)

    def create_run(
        self,
        *,
        source_url: str,
        active_key: str,
        api_mode: str,
        scope: str,
    ) -> tuple[dict[str, Any], bool]:
        existing = self.find_active(active_key)
        if existing:
            return existing, False
        identifier = secrets.token_hex(16)
        now = utc_now()
        try:
            self.database.execute(
                """
                INSERT INTO pipeline_runs(
                    id,source_url,active_key,api_mode,scope,status,stage,
                    created_at,updated_at
                ) VALUES (?,?,?,?,?,'queued','resolve',?,?)
                """,
                (identifier, source_url, active_key, api_mode, scope, now, now),
            )
        except sqlite3.IntegrityError:
            existing = self.find_active(active_key)
            if existing:
                return existing, False
            raise
        run = self.get_run(identifier)
        assert run is not None
        return run, True

    def get_run(self, identifier: str) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pipeline_runs WHERE id=?", (identifier,)
        )
        if row is None:
            return None
        run = self._decode_run(row)
        assert run is not None
        run["items"] = self.list_items(identifier)
        run["artifacts"] = self.list_artifacts(identifier)
        run["snapshot"] = self.get_snapshot(identifier)
        return run

    def list_runs(self, limit: int = 30, status: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        if status:
            rows = self.database.fetch_all(
                "SELECT * FROM pipeline_runs WHERE status=? "
                "ORDER BY updated_at DESC,created_at DESC LIMIT ?",
                (status, limit),
            )
        else:
            rows = self.database.fetch_all(
                "SELECT * FROM pipeline_runs "
                "ORDER BY updated_at DESC,created_at DESC LIMIT ?",
                (limit,),
            )
        result = []
        for row in rows:
            run = self._decode_run(row)
            assert run is not None
            counts = self.database.fetch_one(
                "SELECT "
                "SUM(status='completed') completed,"
                "SUM(status='failed') failed,"
                "SUM(status='running') running,"
                "COUNT(*) total "
                "FROM pipeline_items WHERE pipeline_id=?",
                (run["id"],),
            ) or {}
            run["item_counts"] = {
                "completed": int(counts.get("completed") or 0),
                "failed": int(counts.get("failed") or 0),
                "running": int(counts.get("running") or 0),
                "total": int(counts.get("total") or 0),
            }
            result.append(run)
        return result

    def active_runs(self) -> list[dict[str, Any]]:
        rows = self.database.fetch_all(
            "SELECT id FROM pipeline_runs WHERE status IN "
            "('queued','parsing','downloading','finalizing') "
            "ORDER BY created_at ASC"
        )
        return [run for row in rows if (run := self.get_run(row["id"])) is not None]

    def delete_run(self, identifier: str) -> bool:
        with self.database.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM pipeline_runs WHERE id=?", (identifier,)
            )
            return cursor.rowcount == 1

    def update_run(self, identifier: str, **values: Any) -> None:
        assignments = ["updated_at=?"]
        params: list[Any] = [utc_now()]
        for key, value in values.items():
            if key in _RUN_JSON_FIELDS:
                assignments.append(f"{_RUN_JSON_FIELDS[key]}=?")
                params.append(json.dumps(value, ensure_ascii=False))
            elif key in _RUN_FIELDS:
                assignments.append(f"{key}=?")
                params.append(value)
            else:
                raise KeyError(f"unknown pipeline run field: {key}")
        params.append(identifier)
        self.database.execute(
            f"UPDATE pipeline_runs SET {','.join(assignments)} WHERE id=?",
            tuple(params),
        )

    def add_items(self, pipeline_id: str, items: list[dict[str, Any]]) -> None:
        now = utc_now()
        values = []
        for ordinal, item in enumerate(items):
            values.append(
                (
                    f"{pipeline_id}:{ordinal}",
                    pipeline_id,
                    ordinal,
                    item.get("job_id"),
                    item.get("source_url") or "",
                    item.get("episode_id"),
                    item.get("bvid"),
                    item.get("season_id"),
                    item.get("ep_id"),
                    item.get("cid"),
                    item.get("page"),
                    item.get("title") or "",
                    item.get("status") or "queued",
                    item.get("error"),
                    json.dumps(item.get("input") or {}, ensure_ascii=False),
                    now,
                    now,
                )
            )
        if not values:
            return
        self.database.executemany(
            """
            INSERT INTO pipeline_items(
                id,pipeline_id,ordinal,job_id,source_url,episode_id,bvid,
                season_id,ep_id,cid,page,title,status,error,input_json,
                created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            values,
        )

    def list_items(self, pipeline_id: str) -> list[dict[str, Any]]:
        rows = self.database.fetch_all(
            "SELECT * FROM pipeline_items WHERE pipeline_id=? ORDER BY ordinal",
            (pipeline_id,),
        )
        items = []
        for row in rows:
            item = dict(row)
            try:
                item["input"] = json.loads(item.pop("input_json") or "{}")
            except (TypeError, ValueError):
                item["input"] = {}
            items.append(item)
        return items

    def update_item(self, identifier: str, **values: Any) -> None:
        assignments = ["updated_at=?"]
        params: list[Any] = [utc_now()]
        for key, value in values.items():
            if key not in _ITEM_FIELDS:
                raise KeyError(f"unknown pipeline item field: {key}")
            assignments.append(f"{key}=?")
            params.append(value)
        params.append(identifier)
        self.database.execute(
            f"UPDATE pipeline_items SET {','.join(assignments)} WHERE id=?",
            tuple(params),
        )

    def item_by_job(self, job_id: int) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pipeline_items WHERE job_id=? ORDER BY created_at DESC LIMIT 1",
            (job_id,),
        )
        if row is None:
            return None
        item = dict(row)
        try:
            item["input"] = json.loads(item.pop("input_json") or "{}")
        except (TypeError, ValueError):
            item["input"] = {}
        return item

    def add_artifact(
        self,
        pipeline_id: str,
        *,
        identifier: str,
        kind: str,
        resource: dict[str, Any] | None = None,
        url: str = "",
        task_id: int | None = None,
        record_id: int | None = None,
    ) -> None:
        self.database.execute(
            """
            INSERT OR IGNORE INTO pipeline_artifacts(
                id,pipeline_id,kind,resource_json,url,task_id,record_id,created_at
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                pipeline_id,
                kind,
                json.dumps(resource, ensure_ascii=False),
                url,
                task_id,
                record_id,
                utc_now(),
            ),
        )

    def list_artifacts(self, pipeline_id: str) -> list[dict[str, Any]]:
        rows = self.database.fetch_all(
            "SELECT * FROM pipeline_artifacts WHERE pipeline_id=? ORDER BY created_at",
            (pipeline_id,),
        )
        return [self._decode_artifact(row) for row in rows]

    def save_snapshot(self, pipeline_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        self.database.execute(
            """
            INSERT OR IGNORE INTO pipeline_release_snapshots(
                pipeline_id,release_title,subtitle,overview,bbcode,markdown,
                html,warnings_json,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                pipeline_id,
                snapshot.get("release_title") or "",
                snapshot.get("subtitle") or "",
                snapshot.get("overview") or "",
                snapshot.get("bbcode") or "",
                snapshot.get("markdown") or "",
                snapshot.get("html") or "",
                json.dumps(snapshot.get("warnings") or [], ensure_ascii=False),
                utc_now(),
            ),
        )
        stored = self.get_snapshot(pipeline_id)
        assert stored is not None
        return stored

    def get_snapshot(self, pipeline_id: str) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            "SELECT * FROM pipeline_release_snapshots WHERE pipeline_id=?",
            (pipeline_id,),
        )
        if row is None:
            return None
        item = dict(row)
        try:
            item["warnings"] = json.loads(item.pop("warnings_json") or "[]")
        except (TypeError, ValueError):
            item["warnings"] = []
        return item
